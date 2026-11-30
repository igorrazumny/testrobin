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
import signal
import subprocess
import tempfile
import threading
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


def launch_limits(ends, clock, max_time, process, cutoff=None):
    """(curl's whole-transfer limit, the process limit) for a child started NOW, or the reason, as a text, why none is
    started. Two different moments on the monotonic clock: `cutoff`, the end of what is being observed (a request may
    not reach past it, and after it none is started: an answer from outside a window is no observation of that window);
    and `ends`, the moment the state's note of this probe promised it would have ended by (curl's own limit keeps two
    seconds' distance from it). Neither is what keeps a removal away from a left-over child: that is the lock."""
    now = clock()
    if cutoff is not None:
        if cutoff - now < 0.5:
            return "the observation window was over"
        max_time = min(max_time, cutoff - now)
    if ends is not None:
        max_time, process = min(max_time, ends - now - 2.0), min(process, ends - now - 1.0)
        if max_time < 0.5:
            return "its promised end was too near"
    return max_time, process


def probe(url, max_time=MAX_TIME, connect=CONNECT, process=PROCESS, run=subprocess.run, clock=time.monotonic, wall=time.time, host=None,
          ends=None, cutoff=None, keep=()):
    """One GET as one curl process, and everything it showed. Nothing is retried, no redirect is followed, no
    configuration file and no proxy is used, no compression is asked for, and a completed 404 or 503 is an answer, not
    a failure. `ended` says how the process ended: "exit" (curl's own exit code is in `exit`), "process-timeout" (this
    side ended it; curl said nothing), "no-program", or "output-failure" (its files could not be made or read). The
    timings are curl's own and cumulative from its start; the wall and monotonic times are this host's.
    With `ends` (a moment on the monotonic clock by which the child must have ended, as the state's note of this probe
    promises) the limits are cut to it at the launch itself, after every preparation here that can take time; when it
    is too near, or `cutoff` (the end of the observation) has come, nothing is started, `ended` is "not-launched" and
    `error` says which. `keep` are file descriptors the child is started with: the command's lock."""
    seen = {"url": url, "host": host, "limits": {"max_time": max_time, "connect": connect, "process": process}, "ended": "exit", "exit": None,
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
        seen["wall_start"], seen["mono_start"] = wall(), clock()
        limits = launch_limits(ends, clock, max_time, process, cutoff)
        if isinstance(limits, str):
            return {**seen, "ended": "not-launched", "error": limits, "wall_end": wall(), "mono_end": clock()}
        max_time, process = limits
        seen["limits"] = {"max_time": max_time, "connect": min(connect, max_time), "process": process}
        args = [CURL, "-q", "--silent", "--show-error", "--noproxy", "*", "--proto", f"={scheme}", "--max-time", f"{max_time:.3f}",
                "--connect-timeout", f"{min(connect, max_time):.3f}", "--retry", "0", "--max-redirs", "0", "--max-filesize", str(BODY_LIMIT),
                "--user-agent", AGENT, "--output", body, "--dump-header", head, "--write-out", "%{json}"]
        args += (["--header", f"Host: {host}"] if host else []) + [url]
        try:
            r = run(args, capture_output=True, text=True, timeout=process, pass_fds=keep)   # on a timeout the child is ended and reaped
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
    if seen["ended"] != "exit":                 # also "not-launched": no observation, and never an answer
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


def note_probe(state, wall, clock=time.monotonic, process=PROCESS):
    """Written before EVERY probe: when it is noted and the latest moment its process may still be running. Returned:
    that same moment on the monotonic clock, read first, so it is never later than the one written down. The probe is
    then launched with limits cut to it (launch_limits), however long this write or anything after it took: the
    promise in the state covers the child's whole life, or no child is started. An
    interrupted command therefore cannot make the run look quieter than it was, and a removal that waits until
    `active_until` does not begin while a probe of a killed command still runs."""
    ends, now = clock() + process + 1.0, wall()
    state["probing"] = {"last_start": now, "active_until": now + process + 1.0, "ended": None}
    mp.save(state)
    return ends


def probing_over(state, wall):
    """Written when a command's probing is over, by that command at its end, or by the next one that finds a note
    without it (the command was killed: its last probe's real end is not known, so it counts as ending only now)."""
    if state.get("probing") and not state["probing"].get("ended"):
        state["probing"]["ended"] = wall()
        mp.save(state)


def quiet_for(state, wall):
    """Seconds since this run's probing is known to have been over; None when the run never probed. Counted from the
    later of the written end and the last probe's promised end; a note without a written end (a killed command), a
    time in the future (the clock went back) or one that does not read is 0: a new full wait."""
    p = state.get("probing")
    if not p:
        return None
    try:
        return max(0.0, wall() - max(float(p["ended"]), float(p["active_until"]))) if p.get("ended") else 0.0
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


# --- a trial (plan sections 13 and 14) -------------------------------------------------------------------------------------
PROBED = ("steady", "wake", "sleep", "cache")       # the kinds that probe; the SOA kinds change the run's zone only
STEADY, PRIMING, CACHE_PRIME = 60, 5, 30.0          # fresh probes of `steady`; priming probes of `wake`; seconds for cache's baseline
STABLE, GAP, SLEEP_WINDOW = 120.0, 3.0, 300.0       # stabilisation; the longest gap that still counts as observing; sleep's window
LOOK_EVERY, ANSWER_WAIT = 5.0, 130.0                # between two looks at Route 53 and the name servers; for the request's answer
LOOK_LIMIT = 170.0                                  # a look's reads are each bounded (one aws call of 120 s, eight dig calls of 5 s): it ends within this


class Void(Exception):
    """The trial observed something it may not conclude from. Its observations stay; nothing is rolled back."""


class OutOfBudget(Exception):
    """The run's two hours ended while the trial observed."""


class Worker:
    """One call on a thread of its own, so that the trial goes on observing while it is outstanding. The thread only
    calls and keeps the result (an exception is kept as the result); the trial alone writes the state and the record."""
    def __init__(self, call):
        self.box = []

        def work():
            try:
                self.box.append(call())
            except Exception as exc:    # noqa: BLE001 (whatever it was, the trial is told and decides)
                self.box.append(exc)
        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()

    def done(self):
        return bool(self.box)

    def wait(self, seconds):
        self.thread.join(seconds)
        return self.done()

    def result(self):
        return self.box[0]


class Tools:
    """What a trial uses to reach outside itself; the tests hand in their own."""
    def __init__(self, **other):
        self.probe, self.observe, self.spawn = probe, observe, Worker
        self.clock, self.wall, self.pause = time.monotonic, time.time, time.sleep
        self.__dict__.update(other)


def values(seen):
    """An observation as the list-or-nothing answer the address's settlement asks for."""
    return [a["value"] for a in seen["answers"]] if holds(seen, [a["value"] for a in seen.get("answers", [])]) else None


def change_status(change):
    """Route 53's word on one change, asked once: "INSYNC", "PENDING" or None."""
    rc, out, _ = mp.aws_.aws("route53", "get-change", "--id", change, "--output", "json")
    try:
        return json.loads(out)["ChangeInfo"]["Status"] if rc == 0 else None
    except (ValueError, KeyError, TypeError):
        return None


def negative_time(state):
    """(the SOA record set of the run's zone as Route 53 lists it, its negative time: the smaller of the record's TTL
    and its MINIMUM field)."""
    z = state["zone"]
    found = [s for s in mp.whole_zone(z["id"]) if s["Name"] == z["name"] and s["Type"] == "SOA"]
    try:
        (soa,) = found
        (value,) = soa["ResourceRecords"]
        return soa, min(int(soa["TTL"]), int(value["Value"].split()[6]))
    except (ValueError, KeyError, IndexError, TypeError):
        raise mp.Refused("the run's zone's SOA did not read as one record of seven fields")


def snapshot(state, tools, expect):
    """The whole allowed state, read now; Refused when any of it is not as written down (plan section 13). Nothing here
    goes through CloudFront: the origin's own answer is fetched at the recorded address with the whole-transfer limit."""
    pilot, d = mp.pilot_part(), state["distribution"]
    dist = mp.aws_.asked("the distribution", "cloudfront", "get-distribution", "--id", d["id"]).get("Distribution") or {}
    if not isinstance(dist.get("DistributionConfig"), dict):
        raise mp.Refused(f"the distribution {d['id']} did not read with its configuration")
    pilot.as_intended(d["id"], dist["DistributionConfig"], d["config"], True)
    if dist.get("Status") != "Deployed":
        raise mp.Refused(f"the distribution {d['id']} does not read Deployed")
    address = pilot.address_state(state)                    # complete record sets; anything else at the name is refused
    entry = (state.get("sets") or {}).get("address")
    if (entry and mp.open_op(entry)) or state.get("pending"):
        raise mp.Refused("a change of the address is unresolved, or a change of this run is still pending; see --status")
    if address != expect:
        raise mp.Refused(f"the address is {address} and this needs it {expect}")
    direct = tools.probe(f"http://{state['endpoint']['address']}/", host=state["bucket"]["name"])
    if classify(direct, state["bucket"]["name"]) != ("origin-shaped", None):
        raise mp.Refused(f"the origin does not give its recorded answer at {state['endpoint']['address']} "
                         f"({classify(direct, state['bucket']['name'])[1]}); nothing was sent")
    name, wanted = state["routing"]["name"], [state["endpoint"]["address"]] if expect == "present" else []
    servers = {s: {"A": tools.observe(s, name, "A"), "TXT": tools.observe(s, name, "TXT")} for s in state["zone"]["servers"]}
    for server, seen in servers.items():
        if not holds(seen["A"], wanted) or not holds(seen["TXT"], [state["routing"]["value"]]):
            raise mp.Refused(f"the name server {server} does not give the measurement name as it must be ({'with' if wanted else 'without'} the address)")
    soa, negative = negative_time(state)
    return {"address": address, "distribution": {"id": d["id"], "status": dist["Status"]}, "origin": {k: direct[k] for k in ("status", "code", "bucket")},
            "servers": servers, "soa": soa, "negative_time": negative, "wall": tools.wall()}


class Trial:
    def __init__(self, state, entry, record, tools, remaining):
        self.state, self.entry, self.record, self.tools = state, entry, record, tools
        self.remaining = remaining      # seconds left of the run's two hours, on this command's monotonic clock
        self.rows, self.fresh_paths, self.lost, self.closing, self.left_running = [], 0, None, False, None
        self.t0 = self.op = self.action = self.sender = self.monitor = self.answer_at = None
        self.looked_at, self.insync_at, self.served_at = None, None, None

    def write(self, line, /, **fields):
        """A line of the record. After the first that could not be kept, nothing more is written and EvidenceLost goes
        up once: the trial stops starting things, and what it already sent stays in the state."""
        if self.lost:
            return
        try:
            self.record.write(line, trial=self.entry["id"], **fields)
        except EvidenceLost as exc:
            self.lost = str(exc)
            raise

    def since(self, mono):
        return None if self.t0 is None or mono is None else round(mono - self.t0, 3)

    def fresh(self):
        self.fresh_paths += 1
        return f"/t/{self.entry['id']}/{self.fresh_paths}", "fresh"

    def probe(self, path, role, end=None):
        """One probe through the distribution, noted in the state before it goes, recorded whole, and returned as its
        row; None when the window `end` is over (asked again at the launch itself, after the note is written: nothing is
        started after the window's end and no request reaches past it). A probe that was not started because its
        promised end was too near is a row with `launched` false: an attempt, and no observation. An unexpected answer
        ends the trial as void."""
        if self.remaining() < 0.5:
            raise OutOfBudget()
        if end is not None and end - self.tools.clock() < 0.5:
            return None
        lease = note_probe(self.state, self.tools.wall, self.tools.clock)
        seen = self.tools.probe(f"https://{self.state['distribution']['domain']}{path}", max_time=MAX_TIME, connect=CONNECT, process=PROCESS,
                                ends=min(lease, self.tools.clock() + self.remaining()), cutoff=end, keep=mp.lock_fds())
        if seen["ended"] == "not-launched" and seen["error"] == "the observation window was over":
            return None
        kind, reason = classify(seen, self.state["bucket"]["name"])
        first = (seen["timings"] or {}).get("time_starttransfer")
        row = {"n": len(self.rows) + 1, "path": path, "role": role, "class": kind, "reason": reason, "launched": seen["ended"] != "not-launched",
               "start": self.since(seen["mono_start"]), "first_byte": self.since(seen["mono_start"] + first) if first else None, "end": self.since(seen["mono_end"]),
               "mono_start": seen["mono_start"], "mono_end": seen["mono_end"], "pop": seen["headers"].get("x-amz-cf-pop"), "ip": seen["remote_ip"]}
        self.rows.append(row)
        self.write("probe", **row, seen=seen)
        if kind == "unexpected":
            raise Void(f"an unexpected answer on {path}: {reason}")
        return row

    def send(self, action, after):
        """The change: journalled, then its one request started on a thread of its own; the probes go on at once.
        `after` is what must still fit into the run's two hours once the request is out (the window, the wait for the
        answer, a look). It is asked before the preparation and again at the launch itself, after everything that can
        take time (the name's reading, the journal, the record's line): when it no longer fits, the request is not
        started, and its entry says so itself (`never_sent`), apart from a request that went out with an unknown
        outcome. Between that last question and the start of the request nothing blocks."""
        pilot = mp.pilot_part()
        if self.remaining() < after:
            raise OutOfBudget()
        op = pilot.prepare_address(self.state, action, self.entry["id"], self.tools.wall)
        entry = pilot.address_entry(self.state)
        args = mp.batch_args(op, entry["zone"], [(action, entry["set"])])
        try:
            self.write("change", phase="journalled", action=action, marker=op["marker"], seq=op["seq"])
            fits = self.remaining() >= after
        except EvidenceLost:
            fits = False
        if not fits:
            op["never_sent"] = {"at": self.tools.wall(), "why": self.lost or "the run's two hours could no longer hold what must follow the change"}
            mp.save(self.state)
            if self.lost:
                raise EvidenceLost(self.lost)
            self.write("change", phase="never-sent", marker=op["marker"])
            raise OutOfBudget()
        self.op, self.action = op, action
        self.t0 = self.tools.clock()
        self.sender = self.tools.spawn(lambda: mp.aws_once(*args))
        self.write("change", phase="request-started", wall=self.tools.wall())

    def look(self):
        """Started as one call; reads only. Route 53's word on the change when its id is known, and every name server's
        own A and TXT answers."""
        name, servers, change, observe_ = self.state["routing"]["name"], list(self.state["zone"]["servers"]), self.op.get("change"), self.tools.observe
        return lambda: {"change": change, "status": change_status(change) if change else None,
                        "servers": {s: {"A": observe_(s, name, "A"), "TXT": observe_(s, name, "TXT")} for s in servers}}

    def take(self, answer):
        if isinstance(answer, Exception):
            answer = (1, "", type(answer).__name__)
        entry = mp.pilot_part().address_entry(self.state)
        accepted = mp.take_answer(self.state, self.op, answer, f"{self.action} A at {entry['set']['Name']}", entry["set"]["Name"])
        self.answer_at = self.since(self.tools.clock())
        self.write("change", phase="answer", at=self.answer_at, change=accepted, said=None if accepted else (answer[2] or "")[:KEPT])

    def collect(self):
        """What came in meanwhile, taken by the trial itself: the request's answer into its operation, and a finished
        look into the record. A new look starts only when the last one is done: a slow one holds nothing up."""
        if not self.sender:
            return
        if self.answer_at is None and self.sender.done():
            self.take(self.sender.result())
        if self.monitor and self.monitor.done():
            seen, self.monitor = self.monitor.result(), None
            at = self.since(self.tools.clock())
            if isinstance(seen, Exception):
                self.write("dns", at=at, unknown=type(seen).__name__)
                return
            self.write("dns", at=at, **seen)
            wanted = [self.state["endpoint"]["address"]] if self.action == "CREATE" else []
            if seen["status"] == "INSYNC" and self.insync_at is None:
                self.insync_at = at
            if self.served_at is None and all(holds(s["A"], wanted) for s in seen["servers"].values()):
                self.served_at = at
        if self.monitor is None and not self.closing and (self.looked_at is None or self.tools.clock() - self.looked_at >= LOOK_EVERY):
            self.looked_at, self.monitor = self.tools.clock(), self.tools.spawn(self.look())

    def rest(self, started):
        """At most one probe a second: a slow answer delays the next one, and nothing is caught up."""
        self.tools.pause(max(0.0, 1.0 - (self.tools.clock() - started)))

    def watch(self, seconds, paths, stop=None):
        """Probes until `seconds` after the request was started, or until stop(row) says so. Returns "window" or "stopped"."""
        end = self.t0 + seconds
        while self.tools.clock() < end:
            started = self.tools.clock()
            row = self.probe(*next(paths), end=end)
            self.collect()
            if row is None or row["end"] > seconds:     # the window is over; an answer from after it is not one of its observations
                break
            if stop and stop(row):
                return "stopped"
            self.rest(started)
        return "window"

    def finish(self):
        """Before the lock is given back. First nothing new is started; then the request's answer and a running look are
        waited for, each for longer than its own calls can take. Whatever came goes into the operation; a record that is
        lost is not written to. If either is still running after that, the trial says so and is not a result: the
        command does not end as valid while work it started may still be going on."""
        self.closing = True
        try:
            if self.sender and self.answer_at is None:
                if not self.sender.wait(ANSWER_WAIT):
                    self.left_running = "the change's request had not ended"
                self.take(self.sender.result() if self.sender.done() else (1, "", "no answer from the aws command"))
        except EvidenceLost:
            pass
        try:
            if self.monitor:
                if not self.monitor.wait(LOOK_LIMIT):
                    self.left_running = self.left_running or "a look at Route 53 and the name servers had not ended"
                self.collect()
        except EvidenceLost:
            pass


class Stable:
    """Whether fresh paths gave only the origin's answer for STABLE seconds without a break in observing. A client
    failure, an error or a gap longer than GAP between two probes starts the count again."""
    def __init__(self):
        self.since = self.last = None
        self.established = False

    def take(self, row):
        if row["role"] != "fresh":
            return self.established
        if row["class"] != "origin-shaped" or (self.last is not None and row["start"] - self.last > GAP):
            self.since = None
        if row["class"] == "origin-shaped" and self.since is None:
            self.since = row["start"]
        self.last = row["start"]
        self.established = self.established or (self.since is not None and row["end"] - self.since >= STABLE)
        return self.established


def told(row):
    return None if row is None else {k: row[k] for k in ("n", "path", "class", "start", "first_byte", "end", "pop", "ip")}


def summary(run, rows):
    fresh = [r for r in rows if r["role"] == "fresh"]
    origin, errors = [r for r in fresh if r["class"] == "origin-shaped"], [r for r in rows if r["class"] == "error-observed"]
    counts = {}
    for r in rows:
        counts[f"{r['role']} {r['class']}"] = counts.get(f"{r['role']} {r['class']}", 0) + 1
    return {"counts": counts, "first_observed_origin_shaped": told(origin[0] if origin else None),
            "last_observed_origin_shaped": told(origin[-1] if origin else None),
            "last_observed_error_within_this_window": told(errors[-1] if errors else None), "last_answer": told(rows[-1] if rows else None),
            "request_started": 0.0 if run.t0 is not None else None, "answer_at": run.answer_at, "insync_first_observed_at": run.insync_at,
            "name_servers_first_observed_at": run.served_at, "times": "seconds after the request was started; each probe with its start, first byte and end",
            "note": "this client's sequence of observations: a new connection per probe, which shows neither another edge host nor a new origin connection"}


def observed_whole(attempts, window):
    """Whether a window was observed: the very rows its result is made of (within()) are not empty, and no attempt had
    to be given up before its start. An attempt that was not started, or an answer dated after the window, is no
    observation of it, and nothing is concluded over absent observations (Validity is judged
    on the same set the result is summed from)."""
    return bool(within(attempts, window)) and all(r["launched"] for r in attempts)


def within(rows, window):
    """The rows that are observations of a window: probes that were started and whose answer (or failure) is dated
    inside it. One dated after its end stays in the record and is no part of what the window showed."""
    return [r for r in rows if r["launched"] and r["end"] <= window]


def steady(run, before):
    run.t0 = run.tools.clock()
    for _ in range(STEADY * 2):                         # sixty probes that were started; an attempt that was not is not one of them
        if len([r for r in run.rows if r["launched"]]) == STEADY:
            break
        started = run.tools.clock()
        run.probe(*run.fresh())
        run.rest(started)
    launched = [r for r in run.rows if r["launched"]]
    return {**summary(run, launched), "complete": len(launched) == STEADY, "attempts_not_started": len(run.rows) - len(launched),
            "took": run.since(run.tools.clock())}


def wake(run, before, unprimed=False):
    primed = []
    if not unprimed:
        for _ in range(PRIMING):
            started = run.tools.clock()
            primed.append(run.probe(*run.fresh()[:1], "prime"))
            run.rest(started)
    stable, window = Stable(), before["negative_time"] + MARGIN
    run.send("CREATE", window + ANSWER_WAIT + LOOK_LIMIT)
    ended = run.watch(window, iter(run.fresh, None), stable.take)
    attempts = [r for r in run.rows if r["role"] == "fresh"]
    after = within(attempts, window)
    seen = summary(run, after)
    last = after[-1]["end"] if after else 0.0
    return {**seen, "window": window, "ended_by": ended, "complete": observed_whole(attempts, window), "attempts_not_started": len([r for r in attempts if not r["launched"]]),
            "dated_after_the_window": len([r for r in attempts if r["launched"] and r["end"] > window]),
            "priming": {"asked": "none (--unprimed: this run sent no probe in the recorded quiet interval; that is not an empty cache)" if unprimed else PRIMING,
                        "classes": [r["class"] for r in primed],
                        "baseline": "not asked for" if unprimed else "the expected error was observed" if any(r["class"] == "error-observed" for r in primed)
                        else "the primed baseline was not established"},
            "recovery": "observed" if seen["first_observed_origin_shaped"] else f"no origin-shaped answer within {window:.0f} s (right-censored)",
            "stabilisation": "established" if stable.established else f"not established: no {STABLE:.0f} s of only origin-shaped answers on fresh paths within the window",
            "error_in_the_last_120_s": any(r["class"] == "error-observed" and r["end"] >= last - STABLE for r in after)}


def sleep(run, before):
    run.send("DELETE", SLEEP_WINDOW + ANSWER_WAIT + LOOK_LIMIT)
    run.watch(SLEEP_WINDOW, iter(run.fresh, None))
    inside = within(run.rows, SLEEP_WINDOW)
    seen = summary(run, inside)
    last = inside[-1]["class"] if inside else None
    return {**seen, "window": SLEEP_WINDOW, "complete": observed_whole(run.rows, SLEEP_WINDOW), "attempts_not_started": len([r for r in run.rows if not r["launched"]]),
            "dated_after_the_window": len([r for r in run.rows if r["launched"] and r["end"] > SLEEP_WINDOW]),
            "tail": {"origin-shaped": "the origin's answer was still observed at the window's end (censored)",
                     "client": "the last answer was a client failure: whether the origin's tail had ended is not known",
                     "error-observed": "an error was the last answer within the window"}.get(last, "nothing was observed")}


def cache(run, before):
    """Self-contained: its own fixed path until CloudFront's error is observed on it, then the create, then ONE request
    a second in all, fixed and fresh in turn. What it can report is a comparison of observations, not a caching time."""
    fixed, began, baseline = f"/fixed/{run.entry['id']}", run.tools.clock(), None
    while run.tools.clock() - began < CACHE_PRIME and baseline is None:
        started = run.tools.clock()
        row = run.probe(fixed, "fixed-prime")
        baseline = row if row["class"] == "error-observed" else None
        if row["class"] == "origin-shaped":
            raise Void("the fixed path gave the origin's answer while the address is absent")
        run.rest(started)
    if baseline is None:
        raise Void(f"no error was observed on the fixed path within {CACHE_PRIME:.0f} s (client failures only establish no baseline); nothing was sent")
    run.send("CREATE", before["negative_time"] + MARGIN + ANSWER_WAIT + LOOK_LIMIT)
    turn, found = {"n": 0}, {}

    def paths():
        while True:
            turn["n"] += 1
            yield (fixed, "fixed") if turn["n"] % 2 else run.fresh()

    def stop(row):
        if row["class"] == "origin-shaped" and (row["role"] == "fresh" or "fresh" in found):
            found.setdefault(row["role"], row)          # the fixed path counts only after a fresh control reached the origin
        return "fixed" in found
    window = before["negative_time"] + MARGIN
    ended = run.watch(window, paths(), stop)
    attempts = [r for r in run.rows if r["role"] in ("fixed", "fresh")]
    after = within(attempts, window)
    same = bool(found.get("fixed")) and (found["fixed"]["pop"], found["fixed"]["ip"]) == (found["fresh"]["pop"], found["fresh"]["ip"]) and found["fresh"]["pop"] is not None
    return {**summary(run, after), "window": window, "ended_by": ended, "complete": observed_whole(attempts, window), "baseline": told(baseline),
            "attempts_not_started": len([r for r in attempts if not r["launched"]]),
            "dated_after_the_window": len([r for r in attempts if r["launched"] and r["end"] > window]),
            "fresh_control_first_origin_shaped": told(found.get("fresh")), "fixed_path_origin_shaped_after_it": told(found.get("fixed")),
            "comparison": ("observed on one edge location and address" if same else "the two answers came from different or unnamed edges: no inference about one cache"
                           if found.get("fixed") else "the fixed path gave no origin-shaped answer after a fresh one within the window"),
            "this_is": "an observed comparison, not a measured caching time; the address stays present"}


def status_lines(state, wall=time.time):
    """For --status, from the state alone: every trial and how far it came, an open change of the address, the last
    probe, a segment of the record that was left with a cut tail, and what is left of the two hours."""
    lines = []
    for t in state.get("trials") or []:
        how = t["ended"] or ("began and has no end written: interrupted, incomplete" if t["started"] else "reserved; it did not begin")
        lines.append(f"trial {t['id']}: {how}" + (f" ({t['why']})" if t.get("why") else ""))
    entry = (state.get("sets") or {}).get("address")
    if entry:
        try:
            waiting = mp.open_op(entry)
        except mp.Refused as exc:
            waiting, lines = None, lines + [f"the address: {exc}"]
        if waiting:
            how = "read as applied, and its propagation is not confirmed" if waiting.get("seen") else "does not read as applied"
            lines.append(f"an open change of the address ({waiting['marker']}, {'DELETE' if waiting in entry['deletes'] else 'CREATE'}) {how}; "
                         "no trial starts and the bucket stays until it is settled (--resolve address)")
    for closed in (state.get("stream") or {}).get("closed") or []:
        lines.append(f"the record's segment {closed['segment']} was left with a line that is not whole ({closed['bytes']} bytes kept as they are)")
    if state.get("probing"):
        lines.append(f"this run's last probe started {max(0, int(wall() - state['probing']['last_start']))} s ago")
    if state.get("distribution"):
        lines.append(f"{budget_left(state, wall):.0f} s of the run's two hours are left for trials (--remove is always allowed)")
    return lines


RUNS = {"steady": steady, "wake": wake, "sleep": sleep, "cache": cache}
STARTS = {"steady": "absent", "wake": "absent", "cache": "absent", "sleep": "present"}
ENDS = {"steady": "absent", "wake": "present", "cache": "present", "sleep": "absent"}


def longest(kind, negative):
    """The seconds a trial of that kind may need, for the question whether it still fits into the budget."""
    return {"steady": STEADY * (MAX_TIME + 1.0), "sleep": SLEEP_WINDOW, "wake": PRIMING * (MAX_TIME + 1.0) + negative + MARGIN,
            "cache": CACHE_PRIME + MAX_TIME + negative + MARGIN}[kind] + ANSWER_WAIT + LOOK_LIMIT


def settle_address_open(state, tools):
    """At a trial's admission, of any kind: an earlier trial left its change of the address open (not confirmed in
    time, or interrupted). It is settled here by reading only: the name must hold now and the
    change be confirmed, by INSYNC for its own id or, without an id, by every name server. Nothing is sent again, and
    the trial it belonged to stays as it ended. What is still unknown or pending stays open, and the check after this
    refuses."""
    held = (state.get("sets") or {}).get("address")
    waiting = mp.open_op(held) if held else None
    if waiting:
        action = "DELETE" if waiting in held["deletes"] else "CREATE"
        if mp.pilot_part().settle_address(state, waiting, action, tools.pause, tools.clock, lambda s, n, k: values(tools.observe(s, n, k))):
            mp.say(f"an earlier change of the address ({waiting['marker']}) is settled now: the name holds and it is confirmed by "
                   f"{waiting['confirmed_by']}. The trial it belonged to stays as it ended")


def trial(kind, unprimed=False, tools=None):
    tools = tools or Tools()
    state = mp.load()
    if kind not in PROBED or (unprimed and kind != "wake"):
        raise mp.Refused(f"a trial is one of {', '.join(PROBED)}; --unprimed belongs to wake")
    if state is None or not (state.get("distribution") or {}).get("id") or not (state.get("bucket") or {}).get("answer"):
        raise mp.Refused("the pilot is not there yet: make measure-parked ARGS=--dns, then ARGS=--pilot")
    if state.get("removed") or state.get("removing"):
        raise mp.Refused(f"the run {state['run']} is removed or being removed; finish with --remove")
    if curl_version() is None or curl_version() < NEEDS:
        raise mp.Refused(f"{CURL} is older than {'.'.join(map(str, NEEDS))} or cannot be run: its size limit would not end a body of unknown length")
    left = budget_left(state, tools.wall)
    if left <= 0:
        raise mp.Refused("the run's two hours are over (or its beginning cannot be read): no new trial starts; make measure-parked ARGS=--remove")
    ends = tools.clock() + left             # this command's own deadline: the persisted anchor once, the monotonic clock from here

    def remaining():
        return ends - tools.clock()
    if still_probing(state, tools.wall):
        mp.say("a probe of an interrupted command may still be running; waiting it out")
        tools.pause(still_probing(state, tools.wall))
    probing_over(state, tools.wall)                     # a note a killed command left: its probing counts as over only now
    for old in unfinished(state):                       # found by this command: they began and wrote no end
        old["ended"], old["why"] = "incomplete", "no end was written; found by a later command"
    mp.save(state)
    mp.settle_pending(state, tools.pause, tools.clock)
    settle_address_open(state, tools)
    before = snapshot(state, tools, STARTS[kind])
    mp.soa_part().gate(state, kind, tools, before["soa"])      # no open SOA change, the SOA the history expects, and the washout
    need, left = longest(kind, before["negative_time"]), remaining()        # asked again: the waits and the reading took time
    if left < need:
        raise mp.Refused(f"a {kind} trial may need {need:.0f} s and {max(0.0, left):.0f} s of the run's two hours are left; it is not started")
    quiet = quiet_for(state, tools.wall)
    if unprimed and quiet is not None and quiet < before["negative_time"] + MARGIN:
        raise mp.Refused(f"--unprimed needs {before['negative_time'] + MARGIN:.0f} s without a probe of this run; {quiet:.0f} s have passed")
    entry = reserve_trial(state, kind, tools.wall)
    try:
        record = Record(state)
        record.write("trial-start", trial=entry["id"], run=state["run"], kind=kind, unprimed=unprimed, before=before,
                     intends={"wake": "CREATE", "cache": "CREATE", "sleep": "DELETE"}.get(kind), quiet_for=quiet, budget_left=left)
    except EvidenceLost as exc:
        raise mp.Refused(f"{exc}; the trial {entry['id']} did not begin and nothing was sent")
    entry["started"] = True
    mp.save(state)
    run, outcome, why, observed = Trial(state, entry, record, tools, remaining), None, None, {}
    was = signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt())) if threading.current_thread() is threading.main_thread() else None
    try:
        observed = wake(run, before, unprimed) if kind == "wake" else RUNS[kind](run, before)
    except Void as exc:
        outcome, why = "void", str(exc)
    except OutOfBudget:
        outcome, why = "incomplete", "the run's two hours ended while it observed"
    except EvidenceLost as exc:
        outcome, why = "incomplete", f"{exc}; nothing further was started"
    except KeyboardInterrupt:
        outcome, why = "incomplete", "interrupted"
    finally:
        run.finish()
        probing_over(state, tools.wall)
        if was is not None:
            signal.signal(signal.SIGTERM, was)
    if why != "interrupted" and run.op is not None:
        # the change's settlement: the name holds now, confirmed by INSYNC or, without an id, by every name server
        settled = mp.pilot_part().settle_address(state, run.op, run.action, tools.pause, tools.clock, lambda s, n, k: values(tools.observe(s, n, k)))
        if not settled and outcome is None:
            outcome, why = "incomplete", "the change is not confirmed; it stays the address's open change (see --status, --resolve address)"
    if outcome is None:
        try:
            observed["after"] = snapshot(state, tools, ENDS[kind])
            mp.soa_part().as_expected(state, observed["after"]["soa"])      # the SOA the history expects, at this reading too
        except mp.Refused as exc:
            outcome, why = "void", f"after the trial: {exc}"
    if outcome is None:
        outcome = "valid" if observed.get("complete") and not run.lost and not run.left_running else "incomplete"
        why = None if outcome == "valid" else run.lost or run.left_running or "the required observations were not completed"
    try:
        run.write("trial-end", outcome=outcome, why=why, observed=observed, summary=None if observed else summary(run, run.rows))
    except EvidenceLost as exc:
        outcome, why = "incomplete", why or str(exc)
    record.close()
    entry["ended"], entry["why"] = outcome, why
    mp.save(state)
    mp.say(f"the trial {entry['id']} ended {outcome}" + (f": {why}" if why else "") + f"; its record is {record.path}")
    for key in ("recovery", "stabilisation", "tail", "comparison"):
        if key in observed:
            mp.say(f"  {key}: {observed[key]}")
    if outcome != "valid":
        raise mp.Refused(f"{outcome.upper()}: the trial {entry['id']} is not a result ({why}). Nothing was rolled back; see --status")
