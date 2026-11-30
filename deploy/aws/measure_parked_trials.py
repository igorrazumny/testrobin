"""REQ-594 clause 6 (the parked measurement plan, sections 13 and 14): the trials of the
parked measurement, beside measure_parked.py (the DNS) and measure_parked_pilot.py (the bucket, the distribution, the
address). This file's first part is the probe: one request through the distribution, as one process of the system's
curl, and what its answer is called.

A probe is this client's observation and nothing more. A new curl process is a new viewer connection; it does not show
that the answer came from another edge host or that CloudFront opened a new connection to its origin. Its shape is not
freshness either: a cached 404 has every mark of the origin's own. What may be concluded from a sequence of probes is
the trial's business, not the probe's.
"""
import json
import os
import re
import subprocess
import tempfile
import time

CURL = "/usr/bin/curl"                      # the system's curl; its capability is checked, not assumed from its name
NEEDS = (8, 4, 0)                           # --max-filesize also ends a body of unknown length from this version on
MAX_TIME, CONNECT, PROCESS = 8.0, 4.0, 12.0     # the whole transfer, the connect, and the process around both, in seconds
BODY_LIMIT, KEPT = 65536, 4096              # what curl may receive, and how much of body, headers and error text is kept
AGENT = "TestRobin-measure-parked/1 (REQ-594)"
VERSION = re.compile(r"curl (\d+)\.(\d+)\.(\d+)")
STATUS = re.compile(r"HTTP/[0-9.]+ (\d{3})")
CODE = re.compile(r"<li>Code: ([A-Za-z0-9]+)</li>")
BUCKET = re.compile(r"<li>BucketName: ([a-z0-9.-]+)</li>")
EXITS = {6: "resolve", 7: "connect", 18: "body-cut", 28: "timeout", 35: "tls", 47: "redirects", 56: "receive", 60: "certificate",
         63: "too-large"}
TIMINGS = ("time_namelookup", "time_connect", "time_appconnect", "time_pretransfer", "time_starttransfer", "time_total")


def curl_version(run=subprocess.run):
    """(major, minor, patch) of the curl this file uses, or None when it cannot be run or does not say."""
    try:
        r = run([CURL, "-q", "--version"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    found = VERSION.match(r.stdout or "")
    return tuple(int(x) for x in found.groups()) if r.returncode == 0 and found else None


def final_headers(text):
    """(status, {lower-case name: value}) of the last header block of a dump: interim blocks (100, 103) come first and
    are not the answer. Names are compared without regard to case; a name given twice keeps its values joined."""
    blocks = [b for b in re.split(r"\r?\n\r?\n", text) if b.strip()]
    if not blocks:
        return None, {}
    lines = blocks[-1].splitlines()
    status = STATUS.match(lines[0]) if lines else None
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            key = name.strip().lower()
            headers[key] = (headers[key] + ", " if key in headers else "") + value.strip()
    return (int(status.group(1)) if status else None), headers


def kept(path):
    """The first KEPT bytes of a file curl wrote, as text; None when it is not there."""
    try:
        with open(path, "rb") as f:
            return f.read(KEPT).decode("utf-8", "replace")
    except OSError:
        return None


def probe(url, max_time=MAX_TIME, connect=CONNECT, process=PROCESS, run=subprocess.run, clock=time.monotonic, wall=time.time):
    """One GET as one curl process, and everything it showed. Nothing is retried, no redirect is followed, no
    configuration file and no proxy is used, no compression is asked for, and a completed 404 or 503 is an answer, not
    a failure. `ended` says how the process ended: "exit" (curl's own exit code is in `exit`), "process-timeout" (this
    side ended it; curl said nothing), "no-program", or "output-failure" (its files could not be made or read). The
    timings are curl's own and cumulative from its start; the wall and monotonic times are this host's."""
    seen = {"url": url, "limits": {"max_time": max_time, "connect": connect, "process": process}, "ended": "exit", "exit": None,
            "error": None, "timings": None, "remote_ip": None, "http_version": None, "status": None, "headers": {}, "head": None,
            "body": None, "code": None, "bucket": None}
    scheme = url.split(":", 1)[0]
    try:
        work = tempfile.TemporaryDirectory()
    except OSError as exc:
        return {**seen, "ended": "output-failure", "error": type(exc).__name__, "wall_start": wall(), "mono_start": clock(),
                "wall_end": wall(), "mono_end": clock()}
    with work as folder:
        head, body = os.path.join(folder, "head"), os.path.join(folder, "body")
        args = [CURL, "-q", "--silent", "--show-error", "--noproxy", "*", "--proto", f"={scheme}", "--max-time", f"{max_time:.3f}",
                "--connect-timeout", f"{connect:.3f}", "--retry", "0", "--max-redirs", "0", "--max-filesize", str(BODY_LIMIT),
                "--user-agent", AGENT, "--output", body, "--dump-header", head, "--write-out", "%{json}", url]
        seen["wall_start"], seen["mono_start"] = wall(), clock()
        try:
            r = run(args, capture_output=True, text=True, timeout=process)      # on a timeout the child is ended and reaped
        except subprocess.TimeoutExpired:
            seen["ended"] = "process-timeout"
            r = None
        except OSError as exc:
            seen["ended"], seen["error"] = "no-program", type(exc).__name__
            r = None
        seen["wall_end"], seen["mono_end"] = wall(), clock()
        if r is None:
            return seen
        seen["exit"], seen["error"] = r.returncode, (r.stderr or "").strip()[:KEPT] or None
        try:
            out = json.loads(r.stdout)
            seen["timings"] = {k: out[k] for k in TIMINGS}
            seen["remote_ip"], seen["http_version"] = out.get("remote_ip") or None, out.get("http_version") or None
        except (ValueError, KeyError, TypeError):
            seen["timings"] = None                                       # a write-out that does not parse is said, not guessed
        seen["head"], seen["body"] = kept(head), kept(body)
        if seen["head"] is None and r.returncode == 0:
            seen["ended"] = "output-failure"
        seen["status"], seen["headers"] = final_headers(seen["head"] or "")
        code, bucket = CODE.search(seen["body"] or ""), BUCKET.search(seen["body"] or "")
        seen["code"], seen["bucket"] = (code.group(1) if code else None), (bucket.group(1) if bucket else None)
    return seen


def classify(seen, bucket):
    """(class, reason) of one probe, without a cause (plan section 13). A failure of the client outranks whatever
    status or body came before it: the beginning of the origin's answer followed by a timeout is `client`.
      origin-shaped   404 from AmazonS3 with the code NoSuchWebsiteConfiguration and this run's bucket name
      error-observed  502, 503 or 504 from CloudFront
      client          the request did not complete here; the reason names how
      unexpected      anything else, also an S3-shaped answer that is not this run's"""
    if seen["ended"] != "exit":
        return "client", seen["ended"]
    if seen["exit"] != 0:
        return "client", EXITS.get(seen["exit"], f"curl-exit-{seen['exit']}")
    if seen["timings"] is None:
        return "client", "write-out"
    server = seen["headers"].get("server")
    if (seen["status"], server, seen["code"], seen["bucket"]) == (404, "AmazonS3", "NoSuchWebsiteConfiguration", bucket):
        return "origin-shaped", None
    if seen["status"] in (502, 503, 504) and server == "CloudFront":
        return "error-observed", str(seen["status"])
    return "unexpected", f"{seen['status']} from {server}"
