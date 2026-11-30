"""REQ-594 clause 6 (the parked measurement plan, sections 13 and 14): the trials of the
parked measurement, beside measure_parked.py (the DNS) and measure_parked_pilot.py (the bucket, the distribution, the
address). This file's first part is the probe: one request through the distribution, as one process of the system's
curl, and what its answer is called.

A probe is this client's observation and nothing more. A new curl process is a new viewer connection; it does not show
that the answer came from another edge host or that CloudFront opened a new connection to its origin. Its shape is not
freshness either: a cached 404 has every mark of the origin's own. What may be concluded from a sequence of probes is
the trial's business, not the probe's.
"""
import calendar
import json
import os
import re
import secrets
import subprocess
import tempfile
import time

mp = globals().get("mp")                    # measure_parked.py hands itself over when it loads this file for --trial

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


# --- the record and the state's facts about trials (plan section 14) -----------------------------------------------------
KINDS = ("steady", "wake", "sleep", "cache", "soa-low", "soa-back")
BUDGET = 7200.0                             # seconds from the run's first live resource (the run's `began`)
MARGIN = 60.0                               # added to a negative time for a washout, a quiet interval and a wake window
HEADER = re.compile(r";; ->>HEADER<<- opcode: QUERY, status: ([A-Z]+), id: [0-9]+")
FLAGS = re.compile(r";; flags:([a-z ]*); QUERY: [0-9]+, ANSWER: ([0-9]+), AUTHORITY: ([0-9]+), ADDITIONAL: [0-9]+")


class EvidenceLost(Exception):
    """A line of the record could not be written. Nothing further is started on evidence that is not kept."""


def budget_left(state, wall):
    """Seconds left of the run's two hours, counted from its first live resource; 0 when the anchor cannot be read or
    the clock stands before it. No new trial work starts at 0; --remove is never asked."""
    try:
        began = calendar.timegm(time.strptime(state["began"], "%Y-%m-%dT%H:%M:%SZ"))
    except (KeyError, TypeError, ValueError):
        return 0.0
    now = wall()
    return 0.0 if now < began else max(0.0, BUDGET - (now - began))


def segment_path(state, number):
    return mp.state_path().with_name(f"measure-parked-{state['run']}.{number}.jsonl")


class Record:
    """The run's record: lines of JSON in segment files beside the state, each line flushed and synced before the
    caller goes on. It is evidence only: no command decides from it. A segment whose tail is not a whole line is never
    appended to: it is closed as it is, its name and length written into the state, and the next line begins a new
    segment, so what an interrupted command left stays identifiable."""
    def __init__(self, state):
        self.state = state
        stream = state.setdefault("stream", {"segment": 1, "closed": []})
        path = segment_path(state, stream["segment"])
        try:
            tail_whole = True
            if path.exists() and path.stat().st_size:
                with open(path, "rb") as f:
                    f.seek(-1, os.SEEK_END)
                    tail_whole = f.read(1) == b"\n"
            if not tail_whole:
                stream["closed"].append({"segment": stream["segment"], "bytes": path.stat().st_size, "whole": False})
                stream["segment"] += 1
                path = segment_path(state, stream["segment"])
            mp.save(state)
            self.path, self.file = path, open(path, "ab")
        except OSError as exc:
            raise EvidenceLost(f"the record could not be opened ({type(exc).__name__})")

    def write(self, line, /, **fields):
        try:
            self.file.write(json.dumps({**fields, "line": line}, sort_keys=True).encode() + b"\n")
            self.file.flush()
            os.fsync(self.file.fileno())
        except (OSError, ValueError) as exc:
            raise EvidenceLost(f"a {line} line of the record could not be written ({type(exc).__name__})")

    def close(self):
        try:
            self.file.close()
        except OSError:
            pass


def reserve_trial(state, kind, wall):
    """A trial's id, written into the state before anything uses it and never used again, whatever fails afterwards.
    Its entry says how far the trial came: reserved; started (its start line is in the record); ended, with the outcome.
    A reserved entry without `started` was not a trial."""
    trials = state.setdefault("trials", [])
    entry = {"id": f"{kind}-{len(trials) + 1}-{secrets.token_hex(4)}", "kind": kind, "reserved_at": wall(), "started": False, "ended": None}
    trials.append(entry)
    mp.save(state)
    return entry


def unfinished(state):
    """The trials that began and have no end written down: interrupted, so incomplete, and never a reason to send
    their change again."""
    return [t for t in state.get("trials") or [] if t["started"] and not t["ended"]]


def note_probe(state, wall, process=PROCESS):
    """Written before EVERY probe: when it starts and the latest moment its process can still be running. An
    interrupted command therefore cannot make the run look quieter than it was."""
    now = wall()
    state["probing"] = {"last_start": now, "active_until": now + process + 1.0}
    mp.save(state)


def quiet_for(state, wall):
    """Seconds since this run's last probe can have been active; None when the run never probed. A recorded time
    that lies in the future (the clock went back, or a probe may still run) is 0: a new full wait."""
    p = state.get("probing")
    if not p:
        return None
    try:
        return max(0.0, wall() - float(p["active_until"]))
    except (KeyError, TypeError, ValueError):
        return 0.0


def still_probing(state, wall):
    """Seconds until a probe of an earlier, interrupted command can no longer be running; 0 when none can."""
    p = state.get("probing") or {}
    try:
        left = float(p.get("active_until", 0)) - wall()
    except (TypeError, ValueError):
        return PROCESS + 1.0
    return min(max(0.0, left), PROCESS + 1.0)


def observe(server, name, kind, run=subprocess.run):
    """What one name server itself says for `kind` at `name`, with what the trials need and the list-or-nothing reader
    does not carry: the response code, whether the answer is authoritative or truncated, each answer's TTL and value,
    and the SOA of the authority section (its TTL and fields; for an answer without data, the negative time's source).
    {"unknown": reason} when the server could not be asked or its answer does not read as one."""
    try:
        r = run(["dig", "+norecurse", "+noall", "+comments", "+answer", "+authority", "+time=2", "+tries=1", kind, name, f"@{server}"],
                capture_output=True, text=True, timeout=5)
    except subprocess.TimeoutExpired:
        return {"unknown": "timeout"}
    except OSError as exc:
        return {"unknown": type(exc).__name__}
    lines = r.stdout.splitlines()
    status = [m.group(1) for m in map(HEADER.fullmatch, lines) if m]
    flags = [m for m in map(FLAGS.match, lines) if m]
    if r.returncode != 0 or len(status) != 1 or len(flags) != 1:
        return {"unknown": f"dig exit {r.returncode}" if r.returncode else "no answer header"}
    rows = [line.split(None, 4) for line in lines if line.strip() and not line.startswith(";")]
    if any(len(f) != 5 or not f[1].isdigit() or f[2] != "IN" for f in rows) or len(rows) != int(flags[0].group(2)) + int(flags[0].group(3)):
        return {"unknown": "the answer's lines do not fit its own counts"}
    answers = [{"ttl": int(f[1]), "value": f[4]} for f in rows[:int(flags[0].group(2))] if f[0] == name and f[3] == kind]
    if len(answers) != int(flags[0].group(2)):
        return {"unknown": "an answer for another name or type"}
    soa = [{"zone": f[0], "ttl": int(f[1]), "fields": f[4].split()} for f in rows[int(flags[0].group(2)):] if f[3] == "SOA"]
    given = flags[0].group(1).split()
    return {"rcode": status[0], "authoritative": "aa" in given, "truncated": "tc" in given, "answers": answers,
            "soa": soa[0] if len(soa) == 1 else None}


def holds(seen, values):
    """Whether an observation is that server's own complete answer with exactly those values (an empty list: its own
    'no such record' or 'no such name')."""
    return ("unknown" not in seen and seen["authoritative"] and not seen["truncated"] and seen["rcode"] in ("NOERROR", "NXDOMAIN")
            and sorted(a["value"] for a in seen["answers"]) == sorted(values))
