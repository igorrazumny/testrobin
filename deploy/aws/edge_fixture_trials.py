"""REQ-594 clause 6, step 6 part 3, the disposable half (the step 6 plan, section 3): the
trials on the run's own disposable distribution (made by make edge-fixture, deploy/aws/edge_fixture_run.py). They show,
before any real traffic moves, that CloudFront's custom error responses for 502, 503 and 504 show the waking page with
status 503, and what a viewer of one fixed path sees when its origin turns from an error to a 200.

make edge-fixture-trials ARGS=--unmapped   with NO custom error response: /_wake/page is the page, /ok is the fixture's
                                           200, and each of /e/502, /e/503, /e/504 arrives as the FIXTURE's own answer
                                           of that code (its body and its identity headers), so that a later 503 with
                                           the page is known to come from that code and not from a failure around it
make edge-fixture-trials ARGS=--map        ONE conditional update adds exactly the three custom error responses
make edge-fixture-trials ARGS=--mapped     each /e/<code> now arrives as 503, text/html and exactly the page's bytes
make edge-fixture-trials ARGS=--flip       one fixed path whose origin answers 503 before a threshold and 200 from it
                                           on, asked once every two seconds beside paths that are new each time
make edge-fixture-trials ARGS=--status     what was recorded; writes nothing

What it claims and what it does not:
- The cache policy is the cutover's own (CachingDisabled). "No caching seen" is a valid result. The flip gives an
  observed INTERVAL for one fixed path at the edges that answered, never a TTL: it is the time between the first
  answer of a new path that showed the origin's 200 and the fixed path's first 200. Without an error seen on the fixed
  path before the threshold the flip is inconclusive, and so is any trial with a client failure or an answer that is
  neither kind.
- An origin that ANSWERS 502, 503 or 504 is exercised; a connection that fails or times out is not, and neither are
  CloudFront's own 503s (capacity, limits), which no custom page replaces.
- The page's script is never run: these are plain GETs. The page's real wake journey is part 4's and the window's.
- Every phase asks under a path that is new for that phase, so nothing asked before can answer for it.
- A phase counts only when the distribution read Deployed and as intended before it AND reads the same ETag after it,
  and is asked only while NO request of the run is unresolved: a waived one counts, because it can still arrive.
Every aws call goes through the run tool's one function (aws_.aws); the only process this file starts is curl.
"""
import fcntl
import hashlib
import importlib.util
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("edge_fixture_run", HERE / "edge_fixture_run.py")
run_ = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run_)
Refused, fixture_ = run_.Refused, run_.fixture_
CURL, AGENT = "/usr/bin/curl", "TestRobin-edge-fixture-trials/1 (REQ-594)"
CODES = (502, 503, 504)
MAX_TIME, CONNECT, PROCESS = 20.0, 5.0, 25.0        # an answer may take the origin's whole time; the process a little longer
BODY_LIMIT = 1 << 20                                # well above the page (74,846 bytes); the whole body is hashed
SPACING = 1.0                                       # seconds between the starts of any two requests
SHOW = 60.0                                         # seconds an unanswered update is looked for before the command stops
FLIP_AHEAD, FLIP_PRIME, FLIP_AFTER, FLIP_CONFIRM = 40, 3, 90.0, 5
KEPT = ("x-fixture", "x-fixture-answer", "x-fixture-clock", "x-cache", "x-amz-cf-pop", "age", "cache-control", "server")
USAGE = "usage: edge_fixture_trials.py --unmapped | --map | --mapped | --flip | --status   (make edge-fixture-trials ARGS=...)"


def say(text):
    print(text, flush=True)


_last_start = [None]


def pace():
    if _last_start[0] is not None:
        wait = _last_start[0] + SPACING - time.monotonic()
        if wait > 0:
            time.sleep(wait)
    _last_start[0] = time.monotonic()


def probe(base, path):
    """One GET of base + path as one curl process: what it showed. Nothing is retried, nothing is decoded."""
    pace()
    seen = {"path": path, "wall_start": time.time(), "ended": "exit", "exit": None, "status": None, "content_type": None, "sha256": None,
            "size": None, "headers": {}}
    with tempfile.TemporaryDirectory() as folder:
        body, head = os.path.join(folder, "body"), os.path.join(folder, "head")
        args = [CURL, "-q", "--silent", "--show-error", "--noproxy", "*", "--proto", "=https", "--max-time", f"{MAX_TIME:.1f}",
                "--connect-timeout", f"{CONNECT:.1f}", "--retry", "0", "--max-redirs", "0", "--max-filesize", str(BODY_LIMIT),
                "--user-agent", AGENT, "--output", body, "--dump-header", head, "--write-out", "%{json}", base + path]
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=PROCESS)
        except subprocess.TimeoutExpired:
            r, seen["ended"] = None, "process-timeout"
        except OSError:
            r, seen["ended"] = None, "no-program"
        seen["wall_end"] = time.time()
        if r is None:
            return seen
        seen["exit"] = r.returncode
        try:
            out = json.loads(r.stdout)
            seen["status"], seen["content_type"] = int(out["http_code"]), out.get("content_type")
        except (ValueError, KeyError, TypeError):
            seen["ended"] = "output-failure"
            return seen
        try:
            data = Path(body).read_bytes()
            seen["sha256"], seen["size"] = hashlib.sha256(data).hexdigest(), len(data)
        except OSError:
            pass
        try:                                            # the last header block is the answer's
            block = Path(head).read_text(errors="replace").replace("\r", "").strip().split("\n\n")[-1]
            for line in block.splitlines()[1:]:
                name, _, value = line.partition(":")
                if name.strip().lower() in KEPT:
                    seen["headers"][name.strip().lower()] = value.strip()
        except OSError:
            pass
    return seen


def kind(seen, run, page_sha):
    """What one answer is: "page:<status>" (exactly the page's bytes as text/html), "fixture:<what the handler meant>"
    (the fixture's own answer: this run's identity, its status and its known body for that answer), "client" (no HTTP
    answer), or "other"."""
    if seen["ended"] != "exit" or seen["exit"] != 0 or seen["status"] is None:
        return "client"
    if seen["sha256"] == page_sha and str(seen["content_type"] or "").startswith("text/html"):
        return f"page:{seen['status']}"
    meant = seen["headers"].get("x-fixture-answer", "")
    key = {"flip-before": "before", "flip-after": "after"}.get(meant, meant)
    status = {"ok": 200, "before": 503, "after": 200}.get(key) or (int(key) if key in ("502", "503", "504") else None)
    if (seen["headers"].get("x-fixture") == run and status == seen["status"] and key in fixture_.BODIES
            and seen["sha256"] == hashlib.sha256(fixture_.BODIES[key].encode()).hexdigest()):
        return f"fixture:{meant}"
    return "other"


def setting(mapped):
    """The run and its distribution as this phase needs them, read now: created, not removed, no request unresolved,
    this account, and ONE reading that is Deployed and exactly as intended with `mapped` error responses."""
    state = run_.load()
    if state is None or not state.get("created") or state.get("removed"):
        raise Refused("there is no created run (make edge-fixture ARGS=--create first); nothing was asked")
    run_.bound(state)
    if run_.open_ops(state):                             # a WAIVED request counts too: it can still arrive and change the run's things
        raise Refused("requests of the run are unresolved, waived ones included (make edge-fixture ARGS=--status): this is no quiet experiment; nothing was asked")
    if tuple(state.get("mapped") or ()) != tuple(mapped):
        raise Refused(f"the run's record says mapped codes {state.get('mapped')}, and this phase needs {list(mapped)}")
    n, res = run_.names(state["run"]), state["resources"]
    wanted = run_.intended(n, res["url"]["host"], res["oac"]["id"], tuple(mapped))
    got = run_.distribution(res["distribution"]["id"])
    wrong = ["it does not exist"] if got is None else run_.differs(wanted, got[2]) or ([] if got[0] == "Deployed" else [f"it is {got[0]}, not Deployed"])
    if wrong:
        raise Refused(f"the distribution {res['distribution']['id']} is not as this phase needs it: " + ", ".join(wrong[:8]) + "; nothing was asked")
    return {"state": state, "run": state["run"], "n": n, "ident": res["distribution"]["id"], "etag": got[1], "base": f"https://{got[4]}",
            "page": res["function"]["package"]["page_sha256"], "host": res["url"]["host"], "oac": res["oac"]["id"]}


def rows_file(run):
    return run_.STATE.with_name(f"edge-fixture-trials-{run}.jsonl")


def keep(s, phase, rows, result):
    """Every answer of the phase as a line of the run's trials file, then the phase's result in the run's record. The
    result counts only when the distribution still has the ETag the phase began with."""
    got = run_.distribution(s["ident"])
    result = dict(result, etag=s["etag"], etag_after=got[1] if got else None, at=run_.stamp())
    if not got or got[1] != s["etag"] or got[0] != "Deployed":
        result.update(passed=False, why="the distribution changed during the phase")
    with open(rows_file(s["run"]), "a") as out:
        for row in rows:
            out.write(json.dumps(dict(row, phase=phase), sort_keys=True) + "\n")
        out.flush()
        os.fsync(out.fileno())
    state = run_.load()
    state.setdefault("trials", {})[phase] = result
    run_.save(state)
    return result


def ask(s, checks):
    """Ask each (path, expected kind); the rows and the paths whose answer was another kind."""
    rows, wrong = [], []
    for path, expected in checks:
        seen = probe(s["base"], path)
        seen["kind"], seen["expected"] = kind(seen, s["run"], s["page"]), expected
        rows.append(seen)
        if seen["kind"] != expected:
            wrong.append(f"{path} was {seen['kind']} (status {seen['status']}), expected {expected}")
        say(f"  {path}: {seen['kind']}, status {seen['status']}, {seen['size']} bytes, x-cache {seen['headers'].get('x-cache')}, pop {seen['headers'].get('x-amz-cf-pop')}")
    return rows, wrong


def phase(name, mapped):
    s = setting(mapped)
    token = secrets.token_hex(6)                         # a path namespace of this phase alone
    say(f"run {s['run']}, phase {name}, distribution {s['ident']} (ETag {s['etag']}), paths under token {token}")
    checks = [(fixture_.PAGE_PATH, "page:200"), (f"/ok/{token}", "fixture:ok")]
    checks += [(f"/e/{code}/{token}", "page:503" if mapped else f"fixture:{code}") for code in CODES]
    rows, wrong = ask(s, checks)
    result = keep(s, name, rows, {"token": token, "passed": not wrong, "why": "; ".join(wrong) or None})
    if not result["passed"]:
        raise Refused(f"phase {name} did NOT pass: {result['why']}")
    say(f"PASSED: phase {name}: " + ("each of 502, 503 and 504 arrived as status 503, text/html and exactly the page's bytes; the page itself and the 200 are untouched"
                                    if mapped else "the page is the page, the 200 is the fixture's, and 502, 503 and 504 each arrived as the fixture's own answer of that code"))
    return 0


def mapping():
    """ONE conditional update that adds exactly the three custom error responses. Like every request of the run it is
    never sent again while it is unanswered (the run tool's send refuses that): it is settled only by a reading that
    shows the mappings, and until then the command stops and is run again later."""
    state = run_.load()
    if state is None or not state.get("created") or state.get("removed"):
        raise Refused("there is no created run; nothing was changed")
    run_.bound(state)
    n, res = run_.names(state["run"]), state["resources"]
    ident = res["distribution"]["id"]
    plain = run_.intended(n, res["url"]["host"], res["oac"]["id"], ())
    wanted = run_.intended(n, res["url"]["host"], res["oac"]["id"], CODES)
    got = run_.distribution(ident)
    if got is None:
        raise Refused(f"the distribution {ident} does not exist; nothing was changed")
    if run_.differs(wanted, got[2]):
        if run_.differs(plain, got[2]):
            raise Refused(f"the distribution {ident} is neither as made nor as mapped; nothing was changed")
        passed = (state.get("trials") or {}).get("unmapped") or {}
        if not passed.get("passed") or passed.get("etag_after") != got[1] or got[0] != "Deployed":
            raise Refused("the unmapped phase has not passed on the distribution as it is now (its ETag, Deployed); run --unmapped first; nothing was changed")
        if [o for o in run_.open_ops(state) if (o["resource"], o["kind"]) != ("distribution", "update") or o.get("waived")]:
            raise Refused("other requests of the run are unresolved, waived ones included; nothing was changed")
        op = run_.with_config(wanted, lambda path: run_.send(state, "update", "distribution", "UpdateDistribution", "cloudfront", "update-distribution",
                                                           "--id", ident, "--if-match", got[1], "--distribution-config", path))
        if op["outcome"] == "refused":
            raise Refused(f"the update was refused ({op['detail']}); nothing was changed by it")
        say(f"the update against ETag {got[1]} is {op['outcome']}; reading until the distribution shows the three mappings")
        end = time.monotonic() + SHOW
        while True:
            got = run_.distribution(ident)
            if got is None or not run_.differs(wanted, got[2]) or time.monotonic() >= end:
                break
            time.sleep(run_.PAUSE)
        if got is None or run_.differs(wanted, got[2]):
            raise Refused("the distribution does not show the mappings yet and the update's outcome is in the record; run --map again "
                          "later: the update is looked for, and it is not sent again while it is unanswered")
    if not [o for o in state["ops"] if (o["resource"], o["operation"]) == ("distribution", "UpdateDistribution")]:
        raise Refused(f"the distribution {ident} shows the three mappings and this run's record holds no request that made them; nothing was changed")
    state["mapped"] = list(CODES)
    run_.save(state)
    run_.settle(state, "distribution", "update", "read with exactly the three mappings")
    got = run_.settled_deployed(ident, wanted)
    say(f"DONE: the distribution {ident} holds exactly the three custom error responses (as intended and Deployed in one reading, ETag {got[1]})")
    return 0


def flip():
    s = setting(CODES)
    first = probe(s["base"], f"/ok/{secrets.token_hex(6)}")
    if kind(first, s["run"], s["page"]) != "fixture:ok":
        raise Refused("the fixture's 200 did not arrive; nothing was measured")
    lag = first["wall_end"] - float(first["headers"]["x-fixture-clock"])
    if not -2.0 <= lag <= MAX_TIME:
        raise Refused(f"the function's clock and this machine's differ by {lag:.1f} s; nothing was measured")
    threshold = int(float(first["headers"]["x-fixture-clock"])) + FLIP_AHEAD      # by the FUNCTION's clock, which decides
    fixed = f"/flip/{threshold}/fixed-{secrets.token_hex(6)}"
    say(f"run {s['run']}, the flip: the fixed path {fixed}; the origin answers 503 before {threshold} (its clock) and 200 from it on")
    rows, fresh_ok, fixed_ok, primed, last_error, confirm, void = [first], None, None, 0, None, 0, []
    end = time.monotonic() + FLIP_AHEAD + FLIP_AFTER
    while time.monotonic() < end and confirm < FLIP_CONFIRM and not void:
        asked = [fixed]
        if time.time() - lag >= threshold - 4:           # near the threshold and after it, a new path BEFORE every fixed one
            asked.insert(0, f"/flip/{threshold}/new-{secrets.token_hex(6)}")
        for path in asked:
            seen = probe(s["base"], path)
            seen["kind"], seen["fixed"] = kind(seen, s["run"], s["page"]), path == fixed
            rows.append(seen)
            if seen["kind"] not in ("page:503", "fixture:flip-after"):
                void.append(f"{path} was {seen['kind']} (status {seen['status']})")
            elif seen["fixed"] and seen["kind"] == "page:503":
                if fixed_ok is not None:
                    void.append("the fixed path showed the error again after its 200")
                primed, last_error = primed + (fresh_ok is None), seen["wall_start"]
            elif seen["fixed"]:
                fixed_ok, confirm = fixed_ok or seen["wall_start"], confirm + 1
            elif seen["kind"] == "fixture:flip-after" and fresh_ok is None:
                fresh_ok = seen["wall_start"]
    result = {"fixed": fixed, "threshold": threshold, "primed_errors": primed, "passed": False, "why": None,
              "pops": sorted({r["headers"].get("x-amz-cf-pop") for r in rows if r["headers"].get("x-amz-cf-pop")})}
    if void:
        result["why"] = "VOID: " + "; ".join(void)
    elif primed < FLIP_PRIME or fresh_ok is None:
        result["why"] = f"INCONCLUSIVE: {primed} errors were seen on the fixed path before a new path showed the 200 (needed {FLIP_PRIME}), or no new path showed it"
    elif fixed_ok is None:
        result.update(passed=True, last_error_after=round(last_error - fresh_ok, 3), first_ok_after=None,
                      why=f"the fixed path still showed the error {last_error - fresh_ok:.1f} s after a new path showed the 200, when the observing ended")
    else:
        result.update(passed=True, last_error_after=round(last_error - fresh_ok, 3), first_ok_after=round(fixed_ok - fresh_ok, 3))
    result = keep(s, "flip", rows, result)
    if not result["passed"]:
        raise Refused(f"the flip gives no result: {result['why']}")
    say(f"OBSERVED (an interval at the edges {result['pops']}, not a caching time): counted from the first new path that showed the origin's 200, the fixed path "
        f"showed the error last at {result['last_error_after']} s and its 200 first at {result['first_ok_after']} s; {primed} errors were seen on it before")
    return 0


def status():
    state = run_.load()
    if state is None:
        say("there is no run")
        return 0
    say(f"run {state['run']}: mapped codes {state.get('mapped')}; the answers are in {rows_file(state['run'])}")
    for name in ("unmapped", "mapped", "flip"):
        say(f"  {name}: {json.dumps((state.get('trials') or {}).get(name), sort_keys=True)}")
    return 0


def main(argv):
    if len(argv) != 1 or argv[0] not in ("--unmapped", "--map", "--mapped", "--flip", "--status"):
        print(USAGE, file=sys.stderr)
        return 1
    try:
        if argv[0] == "--status":
            return status()
        run_.STATE.parent.mkdir(mode=0o700, exist_ok=True)
        with open(run_.STATE.with_suffix(".lock"), "a") as lock:      # the run tool's own lock: no create or remove meanwhile
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused("another make edge-fixture or edge-fixture-trials is running; nothing was changed") from None
            return {"--unmapped": lambda: phase("unmapped", ()), "--map": mapping, "--mapped": lambda: phase("mapped", CODES), "--flip": flip}[argv[0]]()
    except Refused as stop:
        say(f"NOT DONE: {stop}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
