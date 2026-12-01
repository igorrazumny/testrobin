"""REQ-594 clause 6, step 6 part 3 (the step 6 plan, section 3): the controlled check's
measuring, through app.testrobin.ai only.

make edge-measure ARGS=--baseline   before make edge-check ARGS=--add: what the path and the controls answer today
make edge-measure ARGS=--compare    after --add is Deployed (and again after --remove): the path against the baseline
make edge-measure ARGS=--park       one change of the origin name to parked, observed from before it to after it
make edge-measure ARGS=--live       the same for live (the task is proved first, as make origin ARGS=--live does)
make edge-measure ARGS=--wrong-header   the task refuses a wrong origin header on 8443
make edge-measure ARGS=--status     what the run's record holds; reads only

The path is /assets/icon-32.png, the one path make edge-check sends to the app's task directly. What is observed is
what a viewer gets, nothing more is claimed: CloudFront may answer an error from its error cache (10 s by default), and
a query string is no way around a cache, so none is added and no answer is called "fresh from the origin".

The rules it keeps (the pilot's, the parked measurement plan, sections 13 and 14):
- One GET a second at most, for every request this command makes (the path and the controls alike), each one curl
  process with its own limits, no retry, no redirect, HTTPS only. A probe's row is on disk before the next one starts. An answer is "origin" only as status 200, image/png and exactly the
  baseline's bytes (its SHA-256); "error" only as 502, 503 or 504 from CloudFront; a request that did not complete
  here is "client"; everything else is "unexpected" and makes the observation void.
- Probes run BEFORE the change and through it: five answers first, which must all be what the starting state gives;
  then the change's COMMAND is launched on a thread of its own (make origin's own code, unchanged) while the probing
  goes on. What is timed here is that command: its launch, and its end as the thread itself noted it. The request to
  Route 53, its acknowledgment and INSYNC are make origin's own evidence: the summary carries the journal's entry of
  the change (its id and times) and claims nothing finer.
- One measuring command at a time: a lock is held from the first reading to the last line, so one observation's
  window never holds another's change. Other writers (make origin, make edge-check, a deploy) are not excluded by it:
  the window is attended and frozen, and the run checks afterwards that nothing else moved.
- Before a change: the distribution is Deployed, its record has no open change, it holds exactly the check's two
  entries and no other user of the test origin, and the check's behaviour is the first one that matches the path (an
  earlier pattern would send it elsewhere); the mover's journal has no open change. Otherwise nothing is started. The
  same is read again after the observation, with the distribution's ETag and the journal's revision: an observation
  during which any of it moved, whose own change is not the journal's next revision, or whose last thirty answers
  are not all the new kind, is kept and marked NOT USABLE.
- The controls (the login page, /health, /_wake/status) are asked before and after each observation and must answer
  as in the baseline: they go through the load balancer and must not notice anything.
- The record is a file of whole lines under ~/.testrobin/; it holds no secret (the origin header is never used here
  except in --wrong-header, which sends a fixed WRONG value).
Standard library only; it calls curl and, through make origin's and make edge-check's code, the aws command.
"""
import fcntl
import fnmatch
import hashlib
import importlib.util
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


edge_ = _load("edge_check", HERE / "edge_check.py")
origin_, Refused = edge_.origin_, edge_.Refused
served_ = origin_.served_
CURL, AGENT = "/usr/bin/curl", "TestRobin-edge-measure/1 (REQ-594)"
BASE = "https://app.testrobin.ai"
PATH = edge_.PATH
CONTROLS = ("/", "/health", "/_wake/status")
MAX_TIME, CONNECT, PROCESS, BODY_LIMIT = 8.0, 4.0, 12.0, 1 << 20
PRIME, TAIL = 5, {"parked": 180.0, "live": 120.0}       # answers before the change; seconds observed after the command ended
LIMIT = 900.0                                           # the observing never goes on longer than this (the change's command is still waited for)
SETTLED = 30                                            # the last answers of an observation that must all be the new kind, in a row
SPACING = 1.0                                           # seconds between the starts of any two requests this command makes
WRONG = "edge-measure-deliberately-wrong-origin-header-value"
RECORD = Path.home() / ".testrobin" / "edge-measure.jsonl"
USAGE = "usage: edge_measure.py --baseline | --compare | --park | --live | --wrong-header | --status   (make edge-measure ARGS=...)"


def say(text):
    print(text, flush=True)


_last_start = [None]


def pace():
    """Wait until SPACING after the last request's start; the one rate for everything this command asks."""
    if _last_start[0] is not None:
        wait = _last_start[0] + SPACING - time.monotonic()
        if wait > 0:
            time.sleep(wait)
    _last_start[0] = time.monotonic()


def probe(path):
    """One GET of BASE + path as one curl process: what it showed, with this host's times. Nothing is retried."""
    pace()
    seen = {"path": path, "wall_start": time.time(), "mono_start": time.monotonic(), "ended": "exit", "exit": None, "status": None,
            "content_type": None, "server": None, "x_cache": None, "sha256": None, "size": None, "time_total": None}
    with tempfile.TemporaryDirectory() as folder:
        body, head = os.path.join(folder, "body"), os.path.join(folder, "head")
        args = [CURL, "-q", "--silent", "--show-error", "--noproxy", "*", "--proto", "=https", "--max-time", f"{MAX_TIME:.1f}",
                "--connect-timeout", f"{CONNECT:.1f}", "--retry", "0", "--max-redirs", "0", "--max-filesize", str(BODY_LIMIT),
                "--user-agent", AGENT, "--output", body, "--dump-header", head, "--write-out", "%{json}", BASE + path]
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=PROCESS)
        except subprocess.TimeoutExpired:
            r, seen["ended"] = None, "process-timeout"
        except OSError:
            r, seen["ended"] = None, "no-program"
        seen["wall_end"], seen["mono_end"] = time.time(), time.monotonic()
        if r is None:
            return seen
        seen["exit"] = r.returncode
        try:
            out = json.loads(r.stdout)
            seen["status"], seen["content_type"], seen["time_total"] = int(out["http_code"]), out.get("content_type"), out.get("time_total")
        except (ValueError, KeyError, TypeError):
            seen["ended"] = "output-failure"
            return seen
        try:
            data = Path(body).read_bytes()
            seen["sha256"], seen["size"] = hashlib.sha256(data).hexdigest(), len(data)
        except OSError:
            pass
        try:                                             # the last header block is the answer's
            block = Path(head).read_text(errors="replace").replace("\r", "").strip().split("\n\n")[-1]
            for line in block.splitlines()[1:]:
                name, _, value = line.partition(":")
                if name.strip().lower() in ("server", "x-cache"):
                    seen[name.strip().lower().replace("-", "_")] = value.strip()
        except OSError:
            pass
    return seen


def classify(seen, baseline):
    """origin | error | client | unexpected, by the module's rules."""
    if seen["ended"] != "exit" or seen["exit"] != 0:
        return "client"
    if seen["status"] == 200 and seen["content_type"] == baseline["content_type"] and seen["sha256"] == baseline["sha256"]:
        return "origin"
    if seen["status"] in (502, 503, 504) and seen["server"] == "CloudFront":
        return "error"
    return "unexpected"


def write(row):
    """One whole line, on disk when this returns."""
    RECORD.parent.mkdir(mode=0o700, exist_ok=True)
    with open(RECORD, "a") as record:
        record.write(json.dumps(row, sort_keys=True) + "\n")
        record.flush()
        os.fsync(record.fileno())


def rows():
    try:
        return [json.loads(line) for line in RECORD.read_text().splitlines() if line.strip()]
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise Refused(f"the record {RECORD} cannot be read as whole lines; nothing was started") from None


def baseline_of(record):
    found = [r for r in record if r.get("kind") == "baseline"]
    if not found:
        raise Refused("no baseline is in the record: run make edge-measure ARGS=--baseline first, before make edge-check ARGS=--add")
    return found[-1]


def controls(baseline=None):
    """Each control's status now; with a baseline, Refused when one differs from it."""
    now = {}
    for path in CONTROLS:
        seen = probe(path)
        now[path] = seen["status"] if seen["ended"] == "exit" and seen["exit"] == 0 else f"client ({seen['ended']}, exit {seen['exit']})"
    if baseline is not None and now != baseline["controls"]:
        raise Refused(f"a control does not answer as in the baseline: {now} against {baseline['controls']}; stop, and make edge-check ARGS=--remove")
    return now


def matches(pattern, path=None):
    """Whether a behaviour's path pattern applies to the path, as CloudFront reads patterns: the leading slash is
    optional (an "assets/*" is "/assets/*"), * is any run of characters, ? is one, and nothing else is special."""
    path = PATH if path is None else path
    pattern = str(pattern)
    pattern = pattern[1:] if pattern.startswith("/") else pattern
    return fnmatch.fnmatchcase(path[1:] if path.startswith("/") else path, pattern.replace("[", "[[]"))


def phase():
    """What the distribution is for the check, as one coherent reading: ("absent" | "present", ETag). Refused unless it
    is Deployed, its record has no open change, and it is exactly one of the two: nothing of the check at all, or the
    recorded pair with the check's behaviour as the FIRST behaviour that matches the path."""
    status, etag, config = edge_.read(edge_.find())
    state = edge_.load()
    if status != "Deployed":
        raise Refused(f"the distribution is {status}, not Deployed; nothing was started")
    if state.get("open"):
        raise Refused("make edge-check has a change whose outcome is not known (make edge-check ARGS=--status); nothing was started")
    if edge_.holds(config, state) == "none":
        return "absent", etag
    first = next((b for b in config["CacheBehaviors"].get("Items") or [] if matches(b.get("PathPattern", ""))), None)
    if first is None or first.get("PathPattern") != PATH or first.get("TargetOriginId") != edge_.CHECK_ID:
        raise Refused(f"the check's entries are there, and the first behaviour that matches {PATH} is "
                      f"{first.get('PathPattern') if first else 'none'}: the path does not go to the test origin; nothing was started")
    return "present", etag


def journal():
    """The mover's published state, with no open change; Refused otherwise."""
    found = origin_.World().load()[1] or {}
    if found.get("open") or not found.get("published"):
        raise Refused("the mover's journal has an open change or no published state: run make origin ARGS=--status; nothing was started")
    return found


def confined():
    """Before an observation: (the distribution's ETag, the mover's journal). The check is there and first for the path,
    nothing is open at the edge or in the journal."""
    there, etag = phase()
    if there != "present":
        raise Refused("the distribution does not hold the check: make edge-check ARGS=--add first; nothing was started")
    return etag, journal()


def baseline():
    if phase()[0] != "absent":
        raise Refused("the distribution already holds the check: the baseline is taken before make edge-check ARGS=--add")
    seen = [probe(PATH) for _ in range(3)]
    first = seen[0]
    if not all(s["ended"] == "exit" and s["exit"] == 0 and s["status"] == 200 and s["sha256"] == first["sha256"]
               and s["content_type"] == "image/png" for s in seen) or not first["sha256"]:
        raise Refused(f"the path {PATH} does not answer three times alike with 200 and image/png: "
                      f"{[(s['status'], s['content_type'], s['ended'], s['exit']) for s in seen]}")
    row = {"kind": "baseline", "at": time.time(), "path": PATH, "status": 200, "content_type": first["content_type"], "sha256": first["sha256"],
           "size": first["size"], "controls": controls()}
    if not all(v == 200 for v in row["controls"].values()):
        raise Refused(f"a control does not answer 200 today: {row['controls']}")
    write(row)
    say(f"BASELINE: {PATH} answers 200, {first['content_type']}, {first['size']} bytes, SHA-256 ...{first['sha256'][-12:]}; "
        f"the controls {', '.join(CONTROLS)} answer 200")
    return 0


def compare():
    base = baseline_of(rows())
    there, etag = phase()
    seen = [probe(PATH) for _ in range(3)]
    kinds = [classify(s, base) for s in seen]
    after = phase()
    write({"kind": "compare", "at": time.time(), "phase": there, "etag": etag, "phase_after": list(after), "classes": kinds, "controls": controls(base)})
    if after != (there, etag):
        raise Refused("the distribution changed while it was compared; run this again")
    if kinds != ["origin"] * 3:
        raise Refused(f"the path does not answer as in the baseline ({kinds}; {[(s['status'], s['size']) for s in seen]}); "
                      + ("make edge-check ARGS=--remove" if there == "present" else "look before going on"))
    say(f"COMPARED: {PATH} answers exactly the baseline's bytes three times, with the check's entries "
        f"{'in place and first for the path' if there == 'present' else 'not there'} (the distribution is Deployed, ETag {etag}); the controls answer as in the baseline")
    return 0


def observe(want):
    """One change of the origin name, observed from before it to after it. Returns the summary row."""
    base = baseline_of(rows())
    etag, before = confined()
    published = before["published"]
    start, after = ("origin", "error") if want == "parked" else ("error", "origin")
    if published["mode"] == want:
        raise Refused(f"the origin name is already {want}: nothing to observe")
    bound = origin_.proved() if want == "live" else None        # as make origin ARGS=--live: the task is proved before anything
    controls(base)
    run = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{want}-{secrets.token_hex(4)}"
    write({"kind": "start", "run": run, "want": want, "at": time.time(), "etag": etag, "published_before": {k: published[k] for k in ("mode", "rev")}})
    began, launched, worker, box, counts, n, tail_ends, tail, streak = time.monotonic(), None, None, [], {}, 0, None, {}, 0
    marks = {"first_after": None, "last_before": None, "last_client": None}

    def void(why, text):
        write({"kind": "void", "run": run, "at": time.time(), "why": why})
        return Refused(text)

    def work(env):
        result = _change(env, want, bound)
        box.append({"result": result, "at": time.time(), "mono": time.monotonic()})     # the end as the command's own thread saw it
    try:
        while True:
            seen = probe(PATH)
            kind = classify(seen, base)
            n += 1
            counts[kind] = counts.get(kind, 0) + 1
            since = None if launched is None else seen["mono_start"] - launched
            write({"kind": "probe", "run": run, "n": n, "class": kind, "since_launch": since,
                   **{k: seen[k] for k in ("wall_start", "wall_end", "status", "content_type", "sha256", "size", "server", "x_cache", "ended", "exit", "time_total")}})
            if kind == "unexpected":
                raise void(f"an unexpected answer: {seen['status']}, {seen['size']} bytes",
                           f"VOID: probe {n} got an answer that is neither the baseline's nor CloudFront's error ({seen['status']}); the change "
                           + ("was launched and is NOT undone: its command is waited for, then read make origin ARGS=--status" if launched else "was not launched"))
            if launched is None:
                if kind != start:
                    raise void(f"before the change probe {n} was {kind}, not {start}", f"before the change the path answers {kind}, not {start}; nothing was launched")
                if n >= PRIME:
                    env = origin_.World(changing=True)
                    launched = time.monotonic()
                    write({"kind": "command-launched", "run": run, "at": time.time(), "want": want})
                    worker = threading.Thread(target=work, args=(env,))
                    worker.start()
            else:
                if kind == after and marks["first_after"] is None:
                    marks["first_after"] = since
                if kind == start:
                    marks["last_before"] = since
                if kind == "client":
                    marks["last_client"] = since
                streak = streak + 1 if kind == after else 0
                if box and tail_ends is None:
                    tail_ends = box[0]["mono"] + TAIL[want]
                    write({"kind": "command-ended", "run": run, "at": box[0]["at"], "noticed_at": time.time(), "since_launch": box[0]["mono"] - launched,
                           "result": box[0]["result"]})
                elif tail_ends is not None:
                    tail[kind] = tail.get(kind, 0) + 1
                if tail_ends is not None and time.monotonic() >= tail_ends:
                    break
            if time.monotonic() - began >= LIMIT:
                raise void(f"the observing was not over after {LIMIT:.0f} s", f"the observing did not end within {LIMIT:.0f} s (the change's command is "
                           "still waited for); the change's own state: make origin ARGS=--status")
    finally:
        # The change's command is never cut off by this observation, whatever ended the observing: it is waited for, so
        # that its journal and its receipt are as make origin itself would leave them. Its end is recorded also after a void.
        if worker is not None:
            worker.join()
            if tail_ends is None:
                done = box[0] if box else {"result": None, "at": time.time(), "mono": time.monotonic()}
                write({"kind": "command-ended", "run": run, "at": done["at"], "noticed_at": time.time(), "since_launch": done["mono"] - launched, "result": done["result"]})
    why = []                                              # what makes this observation not usable as a controlled measurement
    try:
        if phase() != ("present", etag):
            why.append("the distribution changed during the observation")
        now = journal()
        last = (now.get("done") or [{}])[-1]
        if (now["published"]["mode"], now["published"]["rev"]) != (want, published["rev"] + 1):
            why.append(f"the mover's journal is at {now['published']['mode']} revision {now['published']['rev']}, not {want} revision {published['rev'] + 1}: "
                       "the change did not happen, or something else changed the name as well")
        receipt = {k: last.get(k) for k in ("seq", "id", "claimed", "closed", "outcome", "confirmed")}
    except Refused as stop:
        why.append(str(stop))
        receipt = None
    if box[0]["result"] != 0:
        why.append(f"the change's command ended with {box[0]['result']!r}")
    if streak < SETTLED:                                  # the old kind going on for a while after the command's end is the tail being measured
        why.append(f"the observation's last {SETTLED} answers are not all the new kind (only the last {streak} are; after the command's end: {tail})")
    summary = {"kind": "summary", "run": run, "want": want, "at": time.time(), "probes": n, "counts": counts, "tail": tail, "command_result": box[0]["result"],
               "command_seconds": box[0]["mono"] - launched, "mover_receipt": receipt, "usable": not why, "why_not": why, "last_in_a_row": streak, **marks,
               "controls_after": controls(base)}
    write(summary)
    return summary


def _change(env, want, bound):
    """make origin's own run(), on the worker's thread; its exit code, or the text of what stopped it."""
    try:
        return origin_.run(env, (want, bound[1] if want == "live" else None), bound=bound)
    except Exception as stop:    # noqa: BLE001 (whatever it was, the observation goes on and records it)
        return f"{type(stop).__name__}: {stop}"


def change(want):
    s = observe(want)
    new, old = ("error", "answer of the app") if want == "parked" else ("answer of the app", "error")
    say(f"OBSERVED ({s['run']}): {s['probes']} probes, {s['counts']}; the command (make origin) took {s['command_seconds']:.1f} s and ended with "
        f"{s['command_result']!r}; its change in the journal: {s['mover_receipt']}. Counted from the command's launch, not from Route 53's "
        f"request: the first {new} at {s['first_after']} s, the last {old} at {s['last_before']} s. After the command's end: {s['tail']}; the last "
        f"{s['last_in_a_row']} answers were all the new kind. "
        "The controls answer as in the baseline")
    if not s["usable"]:
        say("NOT USABLE as a controlled measurement: " + "; ".join(s["why_not"]))
    return 0 if s["usable"] else 1


def wrong_status(address, left, connect=socket.create_connection, context=None):
    """The status of one GET with a WRONG origin header, on the TLS port. Every blocking step gets no more than what is
    left of the check's one deadline, asked again before each of them, each read included; with none left nothing more
    is started."""
    def budget():
        seconds = left()
        if seconds <= 0:
            raise TimeoutError("the check's deadline has passed")
        return min(10.0, seconds)
    context = context or ssl.create_default_context()
    with connect((address, served_.PORT), timeout=budget()) as raw:
        raw.settimeout(budget())
        with context.wrap_socket(raw, server_hostname=served_.NAME) as tls:
            tls.settimeout(budget())
            tls.sendall(f"GET /health HTTP/1.1\r\nHost: {served_.NAME}\r\nX-TestRobin-Origin: {WRONG}\r\nConnection: close\r\n\r\n".encode("ascii"))

            def read(n):
                tls.settimeout(budget())
                return tls.recv(n)
            return served_.status_line(read)


def wrong_header():
    """The task refuses a request that carries a wrong origin header, on 8443, through the certificate check's own rule
    and safeguards. The check's own request (no header) and this one must both be answered 403."""
    def connect(address, left):
        got, end, without = served_.served(address, left)
        wrong = wrong_status(address, left)
        say(f"without the origin header: {without}; with a WRONG origin header: {wrong}")
        return got, end, without if wrong == "403" else f"{wrong} with a wrong origin header"
    code = served_.check(connect=connect)
    write({"kind": "wrong-header", "at": time.time(), "checked": code == 0})
    return code


def status():
    record = rows()
    say(f"the record {RECORD}: {len(record)} lines")
    for row in record:
        if row.get("kind") in ("baseline", "compare", "summary", "void", "wrong-header"):
            say("  " + json.dumps({k: v for k, v in row.items() if k not in ("controls", "controls_after")}, sort_keys=True))
    return 0


def main(argv):
    names = {"--baseline": baseline, "--compare": compare, "--park": lambda: change("parked"), "--live": lambda: change("live"),
             "--wrong-header": wrong_header, "--status": status}
    if len(argv) != 1 or argv[0] not in names:
        print(USAGE, file=sys.stderr)
        return 1
    try:
        if argv[0] == "--status":
            return status()
        RECORD.parent.mkdir(mode=0o700, exist_ok=True)
        with open(RECORD.with_suffix(".lock"), "a") as lock:      # held from the first reading to the last line
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused("another make edge-measure is running; nothing was started") from None
            return names[argv[0]]()
    except (Refused, origin_.Unreadable) as stop:
        say(f"NOT DONE: {stop}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
