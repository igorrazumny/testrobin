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
                                           on, asked every two seconds, each time after a path that is new
make edge-fixture-trials ARGS=--status     what was recorded; writes nothing

What it claims and what it does not:
- The cache policy is the cutover's own (CachingDisabled). "No caching seen" is a valid result. The flip gives an
  observed INTERVAL for one fixed path at the edges that answered, never a TTL: it is the time between the first
  answer of a new path that showed the origin's 200 and the fixed path's first 200. Without three errors seen on the
  fixed path before that the flip is inconclusive; a client failure or an answer that is neither kind voids it.
- An origin that ANSWERS 502, 503 or 504 is exercised; a connection that fails or times out is not, and neither are
  CloudFront's own 503s (capacity, limits), which no custom page replaces.
- The page's script is never run: these are plain GETs. The page's real wake journey is part 4's and the window's.
- Every phase asks under a path that is new for that phase, so nothing asked before can answer for it.
- A phase counts only when the distribution read Deployed and as intended before it AND reads the same ETag after it,
  and is asked only while NO request of the run is unresolved: a waived one counts, because it can still arrive.
- A phase also pins the fixture: the function (its code hash, run id, role, no layer or other setting), its URL, its
  two rights and the access control are read, without changing anything, before and after; a difference voids it.
- The flip is judged per edge location (x-amz-cf-pop): the new path's 200, the fixed path's errors before it and its
  first 200 must all be seen at ONE named location, with this host's monotonic clock; otherwise it is inconclusive.
  No request is launched after the window's end, and an answer that ends after it is kept as late and not used.
- Every answer is on disk, with its phase's token, before the next one is asked.
Every aws call goes through the run tool's one function (aws_.aws); the only process this file starts is curl.
"""
import fcntl
import hashlib
import importlib.util
import inspect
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
FLIP_AHEAD, FLIP_PRIME, FLIP_AFTER, FLIP_CONFIRM = 40, 3, 90.0, 5   # threshold ahead (s), errors wanted before, window after (s), fixed 200s that end it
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


def probe(base, path, deadline=None):
    """One GET of base + path as one curl process: what it showed, with this host's wall and monotonic times and the
    address it reached. Nothing is retried, nothing is decoded. With a deadline (monotonic), the process is started
    only before it: the check is made, and the start is dated, right where curl is launched, after everything local;
    past it, None, and nothing was launched. The request's own time is cut to what is left of the window."""
    seen = {"path": path, "ended": "exit", "exit": None, "status": None, "content_type": None, "sha256": None, "size": None, "remote_ip": None, "headers": {}}
    with tempfile.TemporaryDirectory() as folder:
        body, head = os.path.join(folder, "body"), os.path.join(folder, "head")
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            return None
        most = MAX_TIME if left is None else max(min(MAX_TIME, left), 0.1)
        args = [CURL, "-q", "--silent", "--show-error", "--noproxy", "*", "--proto", "=https", "--max-time", f"{most:.1f}",
                "--connect-timeout", f"{min(CONNECT, most):.1f}", "--retry", "0", "--max-redirs", "0", "--max-filesize", str(BODY_LIMIT),
                "--user-agent", AGENT, "--output", body, "--dump-header", head, "--write-out", "%{json}", base + path]
        seen["wall_start"], seen["mono_start"] = time.time(), time.monotonic()
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=most + (PROCESS - MAX_TIME))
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
            seen["status"], seen["content_type"], seen["remote_ip"] = int(out["http_code"]), out.get("content_type"), out.get("remote_ip")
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


def launch(s, path, deadline=None, **marks):
    """Pace, then ask one path, unless the deadline has passed by then (None: nothing was launched). The answer is
    classified, marked with the phase's token and written to the run's trials file BEFORE the next one is asked, so
    an interruption loses nothing that was seen. An answer that ended after the deadline is kept and marked late."""
    pace()
    if deadline is not None and time.monotonic() >= deadline:
        return None
    # The real probe takes the deadline to the place where curl is started. A stand-in for it that takes only the
    # address and the path is asked without: the check above is then the only one.
    takes_deadline = deadline is not None and len(inspect.signature(probe).parameters) > 2
    seen = probe(s["base"], path, deadline) if takes_deadline else probe(s["base"], path)
    if seen is None:
        return None
    seen.update(kind=kind(seen, s["run"], s["page"]), phase=s["phase"], token=s["token"],
                late=deadline is not None and seen.get("mono_end", seen["mono_start"]) > deadline, **marks)
    note(s, seen)
    return seen


def kind(seen, run, page_sha):
    """What one answer is: "page:<status>" (exactly the page's bytes as text/html), "fixture:<what the handler meant>"
    (the fixture's own answer: this run's identity, its status and its known body for that answer), "client" (no HTTP
    answer), or "other"."""
    if seen["ended"] != "exit" or seen["exit"] != 0 or seen["status"] is None:
        return "client"
    if seen["sha256"] == page_sha and str(seen["content_type"] or "").split(";")[0].strip().lower() == "text/html":
        return f"page:{seen['status']}"
    meant = seen["headers"].get("x-fixture-answer", "")
    key = {"flip-before": "before", "flip-after": "after"}.get(meant, meant)
    status = {"ok": 200, "before": 503, "after": 200}.get(key) or (int(key) if key in ("502", "503", "504") else None)
    if (seen["headers"].get("x-fixture") == run and status == seen["status"] and key in fixture_.BODIES
            and seen["sha256"] == hashlib.sha256(fixture_.BODIES[key].encode()).hexdigest()):
        return f"fixture:{meant}"
    return "other"


def pins(state):
    """The run's fixture as it is NOW, read and judged without changing anything: the function is exactly the one the
    run packaged (code, run id, role, no layer or other setting) under its recorded ARN, its URL is the recorded plain
    AWS_IAM one, its policy is exactly the distribution's two rights, and the access control is the recorded one. What
    is returned is compared again after a phase: a function changed in between leaves CloudFront's ETag as it was."""
    n, res = run_.names(state["run"]), state["resources"]
    facts = run_.function_facts(n)
    wrong = ["the function does not exist"] if facts is None else (
        run_.function_wrong(facts, state["run"], res["function"]["code_sha256"], res["role"]["arn"]) + ["FunctionArn"] * (facts.get("FunctionArn") != res["function"]["arn"]))
    url = run_.url_facts(n) or {}
    host = str(url.get("FunctionUrl", "")).removeprefix("https://").rstrip("/")
    wrong += ["the function's URL"] * (host != res["url"]["host"] or url.get("AuthType") != "AWS_IAM" or url.get("InvokeMode", "BUFFERED") != "BUFFERED" or bool(url.get("Cors")))
    have = run_.statements(n) if facts is not None else {}
    wrong += ["the function's policy"] * (set(have) != set(run_.RIGHTS) or not all(run_.right(have[sid], sid, res["function"]["arn"], res["distribution"]["arn"]) for sid in run_.RIGHTS))
    controls = run_.access_controls(n)
    expected = {"Id": res["oac"]["id"], "Name": n["name"], "Description": n["comment"], "SigningProtocol": "sigv4", "SigningBehavior": "always", "OriginAccessControlOriginType": "lambda"}
    wrong += ["the origin access control"] * (len(controls) != 1 or {k: controls[0].get(k) for k in expected} != expected)
    if wrong:
        raise Refused("the run's fixture is not as the run made it (" + ", ".join(wrong) + "); nothing is asked and nothing counts")
    return {"function": res["function"]["arn"], "code_sha256": facts["CodeSha256"], "last_modified": facts.get("LastModified"), "url": host,
            "oac": res["oac"]["id"], "rights": sorted(have)}


def setting(mapped, phase):
    """The run and everything a phase relies on, read now: created, not removed, this account, NO request unresolved
    (a waived one counts: it can still arrive), ONE reading of the distribution that is Deployed and exactly as
    intended with `mapped` error responses, and the fixture as the run made it. Then the phase's start is written."""
    state = run_.load()
    if state is None or not state.get("created") or state.get("removed"):
        raise Refused("there is no created run (make edge-fixture ARGS=--create first); nothing was asked")
    if run_.rehearsal(state):                           # the edge contract v .6, section 12.1: the trials refuse a rehearsal's run
        raise Refused("the run is the edge tool's REHEARSAL run: the trials do not touch it; nothing was asked")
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
    s = {"run": state["run"], "ident": res["distribution"]["id"], "etag": got[1], "base": f"https://{got[4]}", "page": res["function"]["package"]["page_sha256"],
         "pins": pins(state), "phase": phase, "token": secrets.token_hex(6)}       # a path namespace of this phase alone
    note(s, {"event": "start", "phase": phase, "token": s["token"], "etag": s["etag"], "pins": s["pins"], "at": run_.stamp()})
    return s


def rows_file(run):
    return run_.STATE.with_name(f"edge-fixture-trials-{run}.jsonl")


def note(s, row):
    """One line of the run's trials file, on disk before anything else is asked."""
    with open(rows_file(s["run"]), "a") as out:
        out.write(json.dumps(row, sort_keys=True) + "\n")
        out.flush()
        os.fsync(out.fileno())


def keep(s, result):
    """The phase's result, in the trials file and in the run's record. It counts only when the distribution has the
    ETag the phase began with and is Deployed, and the fixture reads exactly as it did before the phase."""
    got = run_.distribution(s["ident"])
    result = dict(result, phase=s["phase"], token=s["token"], etag=s["etag"], etag_after=got[1] if got else None, pins=s["pins"], at=run_.stamp())
    if not got or got[1] != s["etag"] or got[0] != "Deployed":
        result.update(passed=False, why="the distribution changed during the phase")
    else:
        try:
            after = pins(run_.load())
        except Refused as stop:
            after = str(stop)
        if after != s["pins"]:
            result.update(passed=False, why="the fixture changed during the phase", pins_after=after)
    note(s, dict(result, event="result"))
    state = run_.load()
    state.setdefault("trials", {})[s["phase"]] = result
    run_.save(state)
    return result


def phase(name, mapped):
    s = setting(mapped, name)
    say(f"run {s['run']}, phase {name}, distribution {s['ident']} (ETag {s['etag']}), paths under token {s['token']}")
    checks = [(fixture_.PAGE_PATH, "page:200"), (f"/ok/{s['token']}", "fixture:ok")]
    checks += [(f"/e/{code}/{s['token']}", "page:503" if mapped else f"fixture:{code}") for code in CODES]
    wrong = []
    for path, expected in checks:
        seen = launch(s, path, expected=expected)
        if seen["kind"] != expected:
            wrong.append(f"{path} was {seen['kind']} (status {seen['status']}), expected {expected}")
        say(f"  {path}: {seen['kind']}, status {seen['status']}, {seen['size']} bytes, x-cache {seen['headers'].get('x-cache')}, pop {seen['headers'].get('x-amz-cf-pop')}, {seen.get('remote_ip')}")
    result = keep(s, {"passed": not wrong, "why": "; ".join(wrong) or None})
    if not result["passed"]:
        raise Refused(f"phase {name} did NOT pass: {result['why']}")
    say(f"PASSED: phase {name}: " + ("each of 502, 503 and 504 arrived as status 503, text/html and exactly the page's bytes; the page itself and the 200 are untouched"
                                    if mapped else "the page is the page, the 200 is the fixture's, and 502, 503 and 504 each arrived as the fixture's own answer of that code"))
    return 0


def mapping():
    """ONE conditional update that adds exactly the three custom error responses. Its intent (the distribution, the
    ETag it is sent against, the hash of the configuration it asks for, its place in the record) is written before it
    goes out. Like every request of the run it is never sent again while unanswered. Mappings found on the
    distribution are this run's only by THAT request: answered done or unanswered, never refused or waived (an entry still marked
    "sending" is an unanswered one: the process ended between the request and its receipt), and with
    the distribution on another ETag than the one it was sent against (Any other update
    of the run's, its disable included, is no evidence). No other request of the run may be unresolved."""
    state = run_.load()
    if state is None or not state.get("created") or state.get("removed"):
        raise Refused("there is no created run; nothing was changed")
    if run_.rehearsal(state):                           # section 12.1
        raise Refused("the run is the edge tool's REHEARSAL run: the trials do not touch it; nothing was changed")
    run_.bound(state)
    n, res = run_.names(state["run"]), state["resources"]
    ident = res["distribution"]["id"]
    plain = run_.intended(n, res["url"]["host"], res["oac"]["id"], ())
    wanted = run_.intended(n, res["url"]["host"], res["oac"]["id"], CODES)
    digest = hashlib.sha256(json.dumps(wanted, sort_keys=True).encode()).hexdigest()
    intent, mine = state.get("mapping") or {}, None
    if intent.get("id") == ident and intent.get("config_sha256") == digest and isinstance(intent.get("seq"), int) and 0 < intent["seq"] <= len(state["ops"]):
        op = state["ops"][intent["seq"] - 1]
        if (op["resource"], op["kind"], op["operation"]) == ("distribution", "update", "UpdateDistribution") and op["outcome"] in ("done", "unknown", "sending") and not op.get("waived"):
            mine = op
    if [o for o in run_.open_ops(state) if o is not mine]:
        raise Refused("other requests of the run are unresolved, waived ones included; nothing was changed")
    got = run_.distribution(ident)
    if got is None:
        raise Refused(f"the distribution {ident} does not exist; nothing was changed")
    shows = not run_.differs(wanted, got[2])
    if not shows and run_.differs(plain, got[2]):
        raise Refused(f"the distribution {ident} is neither as made nor as mapped; nothing was changed")
    if shows and (mine is None or got[1] == intent["if_match"]):
        raise Refused(f"the distribution {ident} shows the three mappings and no mapping request of this run explains them; nothing was changed")
    if not shows:
        if mine is not None:
            raise Refused(f"the mapping update (request {mine['seq']} of {mine['at']}, {mine['outcome']}) is in the record and the distribution does not show the mappings; "
                          "it is not sent again. Run --map again later: what it did is looked for")
        passed = (state.get("trials") or {}).get("unmapped") or {}
        if not passed.get("passed") or passed.get("etag_after") != got[1] or got[0] != "Deployed":
            raise Refused("the unmapped phase has not passed on the distribution as it is now (its ETag, Deployed); run --unmapped first; nothing was changed")
        state["mapping"] = {"seq": len(state["ops"]) + 1, "id": ident, "if_match": got[1], "config_sha256": digest, "at": run_.stamp()}
        # What is SENT is the configuration as it was just read, with only its custom error responses replaced: an update
        # must carry CloudFront's own full form of what it filled in at creation (the viewer certificate's source, method
        # and protocol), and the intended form, which names only what the run chose, is refused as InvalidViewerCertificate
        # (met live on 2026-12-02, run 1e78ae92; nothing was changed by it). That reading has no difference from the
        # unmapped intent, so the result has none from the mapped one, which the reading afterwards must show.
        asked = dict(got[2], CustomErrorResponses=wanted["CustomErrorResponses"])
        sent = run_.with_config(asked, lambda path: run_.send(state, "update", "distribution", "UpdateDistribution", "cloudfront", "update-distribution",
                                                            "--id", ident, "--if-match", got[1], "--distribution-config", path))
        if sent["outcome"] == "refused":
            raise Refused(f"the update was refused ({sent['detail']}); nothing was changed by it")
        mine, sent_against = state["ops"][state["mapping"]["seq"] - 1], got[1]
        say(f"the update against ETag {sent_against} is {sent['outcome']}; reading until the distribution shows the three mappings")
        end = time.monotonic() + SHOW
        while True:
            got = run_.distribution(ident)
            if got is None or (not run_.differs(wanted, got[2]) and got[1] != sent_against) or time.monotonic() >= end:
                break
            time.sleep(run_.PAUSE)
        if got is None or run_.differs(wanted, got[2]) or got[1] == sent_against:
            raise Refused("the distribution does not show the mappings yet and the update's outcome is in the record; run --map again "
                          "later: the update is looked for, and it is not sent again while it is unanswered")
    if mine["outcome"] in ("unknown", "sending") and not mine.get("settled"):    # "sending": the process ended between the request and its receipt
        mine["settled"] = "read with exactly the three mappings, on another ETag than the one it was sent against"
    state["mapped"] = list(CODES)
    run_.save(state)
    got = run_.settled_deployed(ident, wanted)
    say(f"DONE: the distribution {ident} holds exactly the three custom error responses (as intended and Deployed in one reading, ETag {got[1]})")
    return 0


def edges(rows):
    """The flip per edge location, from the answers that came in time and name their location. For one location: the
    first new path that showed the origin's 200 there (the control); the errors of the fixed path seen there before
    it; the fixed path's last error and first 200 there. A location is complete only with the control, three errors
    before it, AND the fixed path seen there afterwards or at its 200: its own 200 (a signed interval; negative when
    it came one request before the control) or an error after the control (a lower bound, up to the last time it was
    seen there, not to the window's end). Durations are of this host's monotonic clock."""
    found, void = [], []
    for pop in sorted({r["headers"].get("x-amz-cf-pop") for r in rows if r["headers"].get("x-amz-cf-pop")}):
        mine = [r for r in rows if r["headers"].get("x-amz-cf-pop") == pop]
        fresh = next((r["mono_start"] for r in mine if not r["fixed"] and r["kind"] == "fixture:flip-after"), None)
        errors = [r["mono_start"] for r in mine if r["fixed"] and r["kind"] == "page:503"]
        oks = [r["mono_start"] for r in mine if r["fixed"] and r["kind"] == "fixture:flip-after"]
        if oks and [e for e in errors if e > oks[0]]:
            void.append(f"at {pop} the fixed path showed the error again after its 200")
        primed = len([e for e in errors if fresh is not None and e < fresh])
        later = [e for e in errors if fresh is not None and e > fresh]         # the fixed path seen THERE after the control, still in error
        found.append({"pop": pop, "complete": fresh is not None and primed >= FLIP_PRIME and bool(oks or later), "primed_errors": primed, "confirmed": len(oks),
                      "last_error_after": round(errors[-1] - fresh, 3) if fresh is not None and errors else None,
                      "first_ok_after": round(oks[0] - fresh, 3) if fresh is not None and oks else None,
                      "addresses": sorted({r["remote_ip"] for r in mine if r.get("remote_ip")})})
    return found, void


def flip():
    s = setting(CODES, "flip")
    first = launch(s, f"/ok/{s['token']}", fixed=False)
    try:
        clock = float(first["headers"]["x-fixture-clock"]) if first["kind"] == "fixture:ok" else None
    except (KeyError, ValueError):
        clock = None
    if clock is None:
        raise Refused("the fixture's 200 with its clock did not arrive; nothing was measured")
    threshold = int(clock) + FLIP_AHEAD                  # by the FUNCTION's clock, which alone decides the origin's answer
    fixed = f"/flip/{threshold}/fixed-{s['token']}"
    deadline = time.monotonic() + FLIP_AHEAD + FLIP_AFTER
    say(f"run {s['run']}, the flip: the fixed path {fixed}; the origin answers 503 before {threshold} (its clock) and 200 from it on; a new path is asked before every fixed one")
    rows, void, ended = [], [], False
    while not ended and not void:
        for path in (f"/flip/{threshold}/new-{secrets.token_hex(6)}", fixed):
            seen = launch(s, path, deadline, fixed=path == fixed)
            if seen is None:                             # the window is over: nothing more is launched
                ended = True
                break
            if seen["late"]:
                continue                                 # kept in the file, and no part of the result
            rows.append(seen)
            if seen["kind"] not in ("page:503", "fixture:flip-after"):
                void.append(f"{path} was {seen['kind']} (status {seen['status']})")
        found, relapsed = edges(rows)
        void += relapsed
        ended = ended or any(e["complete"] and e["confirmed"] >= FLIP_CONFIRM for e in found)
    found, _ = edges(rows)
    whole = [e for e in found if e["complete"]]
    result = {"fixed": fixed, "threshold": threshold, "edges": found, "unnamed_answers": len([r for r in rows if not r["headers"].get("x-amz-cf-pop")]),
              "passed": False, "why": None, "primed_errors": None, "last_error_after": None, "first_ok_after": None}
    if void:
        result["why"] = "VOID: " + "; ".join(void)
    elif not whole:
        result["why"] = (f"INCONCLUSIVE: at no single named edge location were {FLIP_PRIME} errors of the fixed path seen before a new path showed the 200 there "
                         f"(locations seen: {[e['pop'] for e in found] or 'none named'}; answers without a location: {result['unnamed_answers']})")
    else:
        result.update(passed=True, **{k: whole[0][k] for k in ("primed_errors", "last_error_after", "first_ok_after")})
        if whole[0]["first_ok_after"] is None:
            result["why"] = (f"at {whole[0]['pop']} the fixed path was last seen {whole[0]['last_error_after']} s after a new path showed the 200, still with the error "
                             "(a lower bound: it was not seen there with its 200)")
    result = keep(s, result)
    if not result["passed"]:
        raise Refused(f"the flip gives no result: {result['why']}")
    for e in whole:
        say(f"OBSERVED at {e['pop']} (an interval at that edge location, not a caching time): counted from the first new path that showed the origin's 200 there, "
            f"the fixed path showed the error last at {e['last_error_after']} s and its 200 first at {e['first_ok_after']} s; {e['primed_errors']} errors were seen on it before")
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
