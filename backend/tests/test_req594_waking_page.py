"""REQ-594: the waking page (deploy/aws/waking-page/index.html) by the wake commands' contract v .4, section 4 (step 6,
part 4 (c)): the visit's wake request apart from the label shown, its episodes, the entry rule, the handoff mark judged by
when the navigation BEGAN, the body with its own hash, and a fresh GET to enter or to retry.

The page's own script runs in Node on a fake clock with stand-ins for the browser (sessionStorage, or window.name when
storage is blocked; location; performance; timers). Every request it sends is answered over a pipe by the REAL wake
function's live handler (deploy/aws/wake/wake.py, handle_live) against a small world: the owner's state on a timeline,
intent#live's wake_pending as the ADDs leave it, the reconciler's record of the owner's task, and faults by request. The
local mock (mock-wake.py) is checked as well. The navigation itself in a real browser is live acceptance (TC-REQ-594-89).
"""
import hashlib
import json
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from backend.tests.test_req594_wake import NOW, event, load, record
from backend.tests.test_req594_wake_live import LIVE
from backend.tests.test_req594_wake_live import owner as owner_item

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "deploy" / "aws" / "waking-page" / "index.html"
MOCK = ROOT / "deploy" / "aws" / "waking-page" / "mock-wake.py"
BODY = b'{"wake":"page"}'
HASH = hashlib.sha256(BODY).hexdigest()
HERE = "/runs?folder=7"
KEY = "testrobin-wake-attempt"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="Node is not installed")
STORAGES = pytest.mark.parametrize("storage", ["session", "blocked"])

_RUNNER = r'''
const fs = require("fs");
const html = fs.readFileSync(process.argv[2], "utf8");
const script = html.slice(html.lastIndexOf("<script>") + 8, html.lastIndexOf("</script>"));
const plan = JSON.parse(process.argv[3]);
const T0 = 1731250000000;                       // the wall clock at the first visit (the wake suite's NOW), ms
let clock = T0, ids = 0, doc = 0, timers = [], current = null, input = "";
const HARNESS = -1;                             // the harness's own timers: never a document's
const tab = { name: plan.preset_name || "" }, store = Object.assign({}, plan.preset_storage || {});
const chunk = Buffer.alloc(65536);
function line() {
  for (;;) {
    const i = input.indexOf("\n");
    if (i >= 0) { const s = input.slice(0, i); input = input.slice(i + 1); return s; }
    let n;
    try { n = fs.readSync(0, chunk, 0, chunk.length, null); } catch (e) { if (e.code === "EAGAIN") continue; throw e; }
    if (n === 0) throw new Error("the driver closed its end");
    input += chunk.toString("utf8", 0, n);
  }
}
function snapshot() { return { stored: plan.storage === "blocked" ? null : (store[plan.key] || null), name: tab.name }; }
function tell(msg) {
  fs.writeSync(1, JSON.stringify(Object.assign({ t: clock - T0, doc: doc }, msg)) + "\n");
  return JSON.parse(line());
}
function timer(owner, fn, ms, every) {
  const t = { id: ++ids, owner: owner, at: clock + Math.max(0, Number(ms) || 0), fn: null };
  t.fn = every ? function () { t.at = clock + Math.max(1, Number(ms) || 0); timers.push(t); fn(); } : fn;
  timers.push(t);
  return t.id;
}
function cancel(id) { timers = timers.filter(function (t) { return t.id !== id; }); }
function end(which) { timers = timers.filter(function (t) { return t.owner !== which; }); }
function split(url) { const q = url.indexOf("?"); return q < 0 ? [url, ""] : [url.slice(0, q), url.slice(q)]; }
const storage = plan.storage === "blocked"
  ? { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); }, removeItem() { throw new Error("blocked"); } }
  : { getItem(k) { return k in store ? store[k] : null; }, setItem(k, v) { store[k] = String(v); }, removeItem(k) { delete store[k]; } };

function visit(begunAt, perf, path, search) {     // a navigation begun at begunAt, whose document runs now
  end(doc);
  doc += 1;
  const me = doc, nodes = {};
  function node(id) {
    if (nodes[id]) return nodes[id];
    let hidden = id === "failed";
    const n = { textContent: "", style: {}, listeners: {}, firstElementChild: { style: {} },
      classList: { add() {}, remove() {} }, setAttribute() {}, removeAttribute() {}, focus() {},
      addEventListener(type, fn) { n.listeners[type] = fn; } };
    Object.defineProperty(n, "hidden", { get() { return hidden; }, set(v) {
      hidden = v; if (id === "failed" && v === false && me === doc) tell({ kind: "failed" }); } });
    return (nodes[id] = n);
  }
  const location = { pathname: path, search: search, hash: plan.hash || "",
    replace(url) { if (me === doc) navigate(url); }, reload() { if (me === doc) tell({ kind: "reload" }); } };
  const window = { AbortController: AbortController, crypto: require("crypto").webcrypto,
    __WAKE_FAIL_AFTER_MS: plan.fail_after_ms || undefined,
    performance: perf === "none" ? undefined : { now() {
      return perf === "nan" ? NaN : clock - begunAt + (perf === "early" ? 3600000 : 0); } } };
  Object.defineProperty(window, "name", { get() { return tab.name; }, set(v) { tab.name = String(v); } });
  const fetch = function (url, o) {
    const reply = tell({ kind: "fetch", url: url, method: o.method || "GET", headers: o.headers || {},
                         body: o.body === undefined ? null : o.body, cache: o.cache || null });
    return new Promise(function (resolve, reject) {
      let settled = false;
      if (o.signal) o.signal.addEventListener("abort", function () {
        if (!settled) { settled = true; tell({ kind: "aborted", url: url }); reject(new Error("aborted")); } });
      if (reply.never) return;
      timer(me, function () {
        if (settled) return;
        settled = true;
        tell({ kind: "answered", url: url });
        resolve({ ok: reply.status >= 200 && reply.status < 300, json() { return Promise.resolve(JSON.parse(reply.body)); } });
      }, reply.after || 0);
    });
  };
  tell(Object.assign({ kind: "load", path: path, search: search, begun: begunAt - T0 }, snapshot()));
  current = nodes;
  new Function("window", "document", "sessionStorage", "location", "fetch", "setTimeout", "clearTimeout",
               "setInterval", "clearInterval", "Date", script)(
    window, { title: "", getElementById: node, querySelectorAll() { return []; } }, storage, location, fetch,
    function (fn, ms) { return timer(me, fn, (Number(ms) || 0) + (plan.throttle_ms || 0), false); }, cancel,
    function (fn, ms) { return timer(me, fn, (Number(ms) || 0) + (plan.throttle_ms || 0), true); }, cancel,
    { now() { return clock; }, parse: Date.parse });
  tell(Object.assign({ kind: "loaded" }, snapshot()));
}
function navigate(url) {                         // the page's own location.replace(url)
  const reply = tell({ kind: "navigate", url: url });
  const begunAt = clock, target = reply.path ? [reply.path, reply.search || ""] : split(url);
  end(doc);
  if (reply.to === "app") { doc += 1; current = null; return; }
  timer(HARNESS, function () { visit(begunAt, reply.perf || "ok", target[0], target[1]); }, reply.lag || 0);
}
(plan.visits || []).forEach(function (v) {      // the visitor's own navigations: begun at v.at, its document v.lag later
  timer(HARNESS, function () {
    const begunAt = clock;
    end(doc);
    timer(HARNESS, function () { visit(begunAt, v.perf || "ok", v.path || plan.path, v.search === undefined ? plan.search : v.search); }, v.lag || 0);
  }, v.at);
});
(plan.clicks || []).forEach(function (c) {
  timer(HARNESS, function () { if (current && current.retry && current.retry.listeners.click) { tell({ kind: "click" }); current.retry.listeners.click(); } }, c.at);
});
async function main() {
  visit(T0 - (plan.first_begun_ms || 0), "ok", plan.path, plan.search);
  for (;;) {
    for (let i = 0; i < 3; i++) await new Promise(function (r) { setImmediate(r); });
    if (!timers.length) break;
    timers.sort(function (a, b) { return a.at - b.at || a.id - b.id; });
    const next = timers.shift();
    if (next.at - T0 > plan.end_ms) break;
    clock = Math.max(clock, next.at);
    next.fn();
  }
  tell(Object.assign({ kind: "end" }, snapshot()));
}
main().catch(function (e) { fs.writeSync(2, String((e && e.stack) || e) + "\n"); process.exit(3); });
'''


class World:
    """The wake function's surroundings for one trace: the owner's state on a timeline of changes (phase, served, and
    whether the reconciler's record of the owner's own task is fresh), intent#live's wake_pending as the ADDs leave it,
    and faults by request ("drop": never reaches the function and is never answered; "late": handled, its answer never
    arrives; {"answer": body}: answered with that body instead; {"after": ms}: answered that late), keyed by the request's
    number or by (method, number of that method). navigations: the answers to the page's own navigations, in order;
    after them the app answers when the owner is awake with a fresh record, else the waking page 300 ms later."""

    def __init__(self, timeline, pending=0, faults=None, navigations=None):
        self.timeline, self.pending, self.adds = sorted(timeline, key=lambda c: c[0]), pending, 0
        self.faults = faults if callable(faults) else dict(faults or {})      # by request, or a function of it
        self.navigations = list(navigations or [])
        self.counts, self.wake = {}, None

    def owner_at(self, t):
        state = {"phase": "asleep", "served": 0, "record": True}
        for at, change in self.timeline:
            if at <= t:
                state.update(change)
        return state

    def fetch(self, msg):
        n = self.counts["all"] = self.counts.get("all", 0) + 1
        m = self.counts[msg["method"]] = self.counts.get(msg["method"], 0) + 1
        fault = self.faults(msg) if callable(self.faults) else self.faults.get((msg["method"], m), self.faults.get(n))
        if fault == "drop":
            return {"never": True}
        if isinstance(fault, dict) and "answer" in fault:
            return {"status": 202, "body": json.dumps(fault["answer"])}
        o, now = self.owner_at(msg["t"]), NOW + msg["t"] / 1000.0
        item = record(at=now if o["record"] else now - 600)
        item.update(owner_item(o["phase"], served=o["served"], pending=o["served"]))
        intent = {"pk": {"S": "intent#live"}, "wake_pending": {"N": str(self.pending)}}
        world = self

        class Db:
            def get_item(self, **asked):
                return {"Item": item if asked["Key"] == {"pk": {"S": "app"}} else intent}

            def update_item(self, **asked):
                world.pending, world.adds = world.pending + 1, world.adds + 1

        class Lam:
            def invoke(self, **asked):
                return {"StatusCode": 202}
        ev = event(msg["method"], msg["url"], headers=msg["headers"], body=msg["body"], isBase64Encoded=False)
        response, _ = self.wake.handle_live(ev, Db, Db, Lam, now, lambda: "", None)
        if fault == "late":
            return {"never": True}
        return dict({"status": response["statusCode"], "body": response["body"]},
                    **({"after": fault["after"]} if isinstance(fault, dict) else {}))

    def navigate(self, msg):
        if self.navigations:
            return self.navigations.pop(0)
        o = self.owner_at(msg["t"])
        return {"to": "app"} if o["phase"] == "awake" and o["record"] else {"to": "page", "lag": 300}


class Trace:
    def __init__(self, events):
        self.events = events

    def of(self, kind, doc=None):
        return [e for e in self.events if e["kind"] == kind and (doc is None or e["doc"] == doc)]

    def requests(self, doc=None):
        return self.of("fetch", doc)

    def posts(self, doc=None):
        return [e for e in self.requests(doc) if e["method"] == "POST"]

    def answer(self, e):
        return json.loads(e["reply"]["body"]) if "body" in e["reply"] else None

    def acks(self):
        return [e for e in self.posts() if not e["reply"].get("never") and (self.answer(e) or {}).get("asked") is True]

    def attempt(self, e, which="stored"):
        raw = e[which] if which == "stored" else e["name"]
        if which == "name":
            raw = raw[len("testrobin-wake:"):] if raw.startswith("testrobin-wake:") else None
        return json.loads(raw) if raw else None


@pytest.fixture
def wake(monkeypatch):
    return load(monkeypatch, LIVE)


@pytest.fixture(scope="module")
def runner(tmp_path_factory):
    path = tmp_path_factory.mktemp("waking-page") / "runner.js"
    path.write_text(_RUNNER)
    return path


def trace(runner, wake, world, storage="session", **plan):
    world.wake = wake
    plan = dict({"storage": storage, "path": "/runs", "search": "?folder=7", "hash": "#top", "end_ms": 400000, "key": KEY}, **plan)
    proc = subprocess.Popen([NODE, str(runner), str(PAGE), json.dumps(plan)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, bufsize=1)
    killer = threading.Timer(90, proc.kill)
    killer.start()
    events = []
    try:
        for raw in proc.stdout:
            msg = json.loads(raw)
            events.append(msg)
            reply = world.fetch(msg) if msg["kind"] == "fetch" else world.navigate(msg) if msg["kind"] == "navigate" else {}
            if msg["kind"] in ("fetch", "navigate"):
                msg["reply"] = reply
            proc.stdin.write(json.dumps(reply) + "\n")
            proc.stdin.flush()
            if msg["kind"] == "end":
                break
    finally:
        killer.cancel()
    proc.stdin.close()
    assert proc.wait(timeout=30) == 0, proc.stderr.read()
    tr = Trace(events)
    check(tr, storage)
    return tr


def check(tr, storage):
    """What holds in every trace: one request at a time in a document; every POST is the page's body with its own hash;
    every navigation is a fresh GET of the visitor's own address, without the fragment; reload() is never used; with
    storage blocked the attempt lives in window.name."""
    open_ = {}
    for e in tr.events:
        if e["kind"] == "fetch":
            assert e["doc"] not in open_, f"two requests at once in document {e['doc']} at {e['t']}"
            open_[e["doc"]] = e
            if e["method"] == "POST":
                assert e["url"] == "/_wake" and e["body"] == BODY.decode()
                assert e["headers"] == {"content-type": "application/json", "x-amz-content-sha256": HASH}
            else:
                assert e["url"] == "/_wake/status" and e["body"] is None
        elif e["kind"] in ("answered", "aborted"):
            open_.pop(e["doc"], None)
    assert not tr.of("reload")
    assert all(n["url"] == HERE for n in tr.of("navigate"))
    if storage == "blocked":
        assert all(e["stored"] is None for e in tr.of("loaded")) and all(e["name"].startswith("testrobin-wake:") for e in tr.of("loaded"))


def stored(tr, e, storage):
    return tr.attempt(e, "stored" if storage == "session" else "name")


def entry(tr):
    """(the navigation to enter, the status read just before it)."""
    nav = tr.of("navigate")[0]
    before = [e for e in tr.requests(nav["doc"]) if e["t"] <= nav["t"]][-1]
    return nav, before


# --- the body and its hash ------------------------------------------------------------------------------------------

def test_the_pages_body_is_the_one_the_function_counts_and_its_hash_is_that_bodys_own():
    text = PAGE.read_text(encoding="utf-8")
    body = json.loads(re.search(r'var WAKE_BODY = (".*");', text).group(1))
    assert body.encode() == BODY == b'{"wake":"page"}'
    assert re.search(r'var WAKE_BODY_SHA256 = "([0-9a-f]{64})";', text).group(1) == HASH
    lines = [line for line in text.splitlines() if "x-amz-content-sha256" in line]
    assert len(lines) == 1 and '"x-amz-content-sha256": WAKE_BODY_SHA256' in lines[0]
    assert "location.reload(" not in text and text.count("location.replace(here())") == 2


# --- the visit's wake request and the entry rule (4.1) --------------------------------------------------------------

@needs_node
@STORAGES
def test_a_visit_during_a_sleeps_parked_wait_is_recorded_at_once_and_enters_on_a_later_awake(runner, wake, storage):
    world = World([(0, {"phase": "parking"}), (40000, {"phase": "asleep"}), (45000, {"phase": "starting", "served": 1}),
                   (90000, {"phase": "awake"})])
    tr = trace(runner, wake, world, storage)
    first = tr.requests()[0]
    assert first["method"] == "POST" and first["t"] == 0 and tr.answer(first)["asked"] is True
    assert tr.answer(first)["state"] == "waking" and world.adds == 1 and len(tr.posts()) == 1
    nav, before = entry(tr)
    assert before["method"] == "GET" and before["t"] >= 90000 and tr.answer(before)["state"] == "awake"
    assert len(tr.of("navigate")) == 1 and not tr.of("failed")


@needs_node
@STORAGES
def test_a_lost_post_is_asked_again_while_the_status_stays_unknown(runner, wake, storage):
    world = World([(0, {"phase": "awake", "record": False}), (25000, {"served": 1, "record": True})],
                  faults={("POST", 1): "drop"})
    tr = trace(runner, wake, world, storage)
    posts = tr.posts()
    assert [p["t"] for p in posts] == [0, 13000] and tr.of("aborted")[0]["t"] == 10000
    assert tr.answer(posts[1])["asked"] is True and world.adds == 1
    nav, before = entry(tr)
    assert before["t"] > posts[1]["t"] and tr.answer(before)["state"] == "awake" and not tr.of("failed")


@needs_node
@STORAGES
def test_an_early_awake_never_enters_before_this_visits_wake_is_recorded(runner, wake, storage):
    early = {"state": "awake", "since": None, "expected_seconds": None, "asked": False}
    world = World([(0, {"phase": "awake"}), (20000, {"served": 1})],
                  faults={("POST", 1): {"answer": early}, ("POST", 2): "late"})
    tr = trace(runner, wake, world, storage)
    posts, acks = tr.posts(), tr.acks()
    assert [p["t"] for p in posts] == [0, 3000, 16000] and acks == [posts[2]]
    assert world.adds == 1 and tr.answer(posts[2])["state"] == "waking"     # the late ADD applied: the third coalesces
    nav, before = entry(tr)
    assert before["method"] == "GET" and before["t"] > acks[0]["t"] and nav["t"] >= 20000


@needs_node
@STORAGES
def test_another_visitors_pending_wake_is_coalesced(runner, wake, storage):
    world = World([(0, {"phase": "asleep"}), (10000, {"phase": "starting", "served": 1}), (40000, {"phase": "awake"})], pending=1)
    tr = trace(runner, wake, world, storage)
    assert tr.acks() == tr.posts()[:1] == [tr.requests()[0]] and world.adds == 0
    assert entry(tr)[0]["t"] >= 40000


@needs_node
@STORAGES
def test_asleep_after_the_record_is_a_new_episode_that_must_be_asked_and_acknowledged_again(runner, wake, storage):
    early = {"state": "awake", "since": None, "expected_seconds": None, "asked": False}
    world = World([(0, {"phase": "asleep"}), (10000, {"phase": "starting", "served": 1}), (20000, {"phase": "asleep"}),
                   (45000, {"phase": "starting", "served": 2}), (70000, {"phase": "awake"})],
                  faults={("POST", 2): {"answer": early}, ("POST", 3): "drop"})
    tr = trace(runner, wake, world, storage)
    posts, acks = tr.posts(), tr.acks()
    assert [p["t"] for p in posts] == [0, 24000, 27000, 40000] and acks == [posts[0], posts[3]] and world.adds == 2
    asleep = [g for g in tr.requests() if g["method"] == "GET" and tr.answer(g)["state"] == "asleep"]
    assert asleep and asleep[0]["t"] == 21000 and all(g["t"] < 24000 for g in asleep)
    nav, before = entry(tr)
    assert before["t"] > acks[1]["t"] and nav["t"] >= 70000 and not tr.of("failed")


@needs_node
@STORAGES
def test_a_new_episode_keeps_the_attempts_deadline(runner, wake, storage):
    world = World([(0, {"phase": "asleep"}), (10000, {"phase": "starting", "served": 1}), (20000, {"phase": "asleep"}),
                   (45000, {"phase": "starting", "served": 2})])
    tr = trace(runner, wake, world, storage)
    assert [f["t"] for f in tr.of("failed")] == [180000] and not tr.of("navigate") and len(tr.acks()) == 2


@needs_node
@STORAGES
def test_a_reload_within_the_attempt_asks_nothing_by_itself(runner, wake, storage):
    world = World([(0, {"phase": "asleep"}), (30000, {"phase": "starting", "served": 1}), (60000, {"phase": "awake"})])
    tr = trace(runner, wake, world, storage, visits=[{"at": 10000}])
    assert [p["t"] for p in tr.posts()] == [0] and tr.requests(2) and all(r["method"] == "GET" for r in tr.requests(2))
    assert stored(tr, tr.of("loaded", 2)[0], storage)["id"] == stored(tr, tr.of("loaded", 1)[0], storage)["id"]
    assert entry(tr)[0]["doc"] == 2 and entry(tr)[0]["t"] >= 60000


@needs_node
@STORAGES
def test_an_answer_after_the_deadline_is_not_acted_on_while_the_tabs_timers_are_held_back(runner, wake, storage):
    """A tab in the background: its timers fire late (here 20 s), its network answers do not. A POST begun before the
    deadline whose asked true arrives after it records nothing; the attempt fails at that answer (W09, section 4.1)."""
    world = World([(0, {"phase": "asleep"})],
                  faults=lambda msg: "drop" if msg["t"] < 150000 else {"after": 25000})
    tr = trace(runner, wake, world, storage, throttle_ms=20000)
    late = [p for p in tr.posts() if p["t"] >= 150000][0]
    assert late["t"] < 180000 < late["t"] + 25000 and tr.answer(late)["asked"] is True and world.adds == 1
    assert [f["t"] for f in tr.of("failed")] == [late["t"] + 25000] and not tr.of("navigate")
    assert stored(tr, tr.of("end")[0], storage)["asked"] is False


@needs_node
@STORAGES
@pytest.mark.parametrize("broken", [{"asked": "yes"}, {"asked": True, "askedAt": None}, {"asked": False, "askedAt": 1731249995000},
                                    {"episode": -1}, {"episode": 1.5}])
def test_a_stored_attempt_whose_wake_record_is_not_of_its_form_starts_a_new_attempt(runner, wake, storage, broken):
    t0 = 1731250000000
    attempt = dict({"id": "a" * 16, "start": t0 - 10000, "seen": t0 - 1000, "reloads": 0, "lastReload": 0, "episode": 0,
                    "asked": True, "askedAt": t0 - 5000, "mark": None}, **broken)
    preset = {"preset_storage": {KEY: json.dumps(attempt)}} if storage == "session" else \
        {"preset_name": "testrobin-wake:" + json.dumps(attempt)}
    tr = trace(runner, wake, World([(0, {"phase": "starting", "served": 1})]), storage, end_ms=20000, **preset)
    assert stored(tr, tr.of("loaded", 1)[0], storage)["id"] != "a" * 16 and tr.requests()[0]["method"] == "POST"


# --- the handoff mark, judged by when the navigation began (4.1) ---------------------------------------

@needs_node
@STORAGES
def test_the_pages_own_slow_get_keeps_the_attempt_beyond_thirty_seconds_and_consumes_the_mark(runner, wake, storage):
    world = World([(0, {"phase": "asleep"}), (5000, {"phase": "starting", "served": 1}), (30000, {"phase": "awake"})],
                  navigations=[{"to": "page", "lag": 35000}])
    tr = trace(runner, wake, world, storage)
    first, second = tr.of("navigate")
    loaded = stored(tr, tr.of("loaded", 2)[0], storage)
    marked = stored(tr, tr.of("load", 2)[0], storage)
    assert first["t"] == 30000 and tr.of("load", 2)[0]["t"] == 65000 and tr.of("load", 2)[0]["begun"] == 30000
    assert marked["mark"] == {"id": marked["id"], "target": HERE, "at": 1731250000000 + 30000}
    assert loaded["id"] == marked["id"] and loaded["mark"] is None and loaded["asked"] is True   # the same attempt; mark consumed
    assert not tr.posts(2) and tr.requests(2) and not tr.of("failed") and second["doc"] == 2


@needs_node
@STORAGES
def test_a_navigation_begun_before_the_deadline_whose_page_runs_after_it_fails_at_once_without_a_new_wake(runner, wake, storage):
    world = World([(0, {"phase": "asleep"}), (5000, {"phase": "starting", "served": 1}), (148000, {"phase": "awake"})],
                  navigations=[{"to": "page", "lag": 35000}])
    tr = trace(runner, wake, world, storage)
    assert tr.of("navigate")[0]["t"] == 150000 and tr.of("load", 2)[0]["t"] == 185000
    assert [(f["doc"], f["t"]) for f in tr.of("failed")] == [(2, 185000)] and not tr.requests(2)
    loaded = stored(tr, tr.of("loaded", 2)[0], storage)
    assert loaded["id"] == stored(tr, tr.of("load", 2)[0], storage)["id"] and loaded["start"] == 1731250000000
    assert loaded["mark"] is None


@needs_node
@STORAGES
def test_a_fresh_navigation_begun_after_the_deadline_starts_a_new_attempt(runner, wake, storage):
    world = World([(0, {"phase": "asleep"}), (5000, {"phase": "starting", "served": 1}), (148000, {"phase": "awake"}),
                   (190000, {"served": 2})], navigations=[{"to": "app"}])
    tr = trace(runner, wake, world, storage, visits=[{"at": 185000}])
    page = tr.of("load")[1]["doc"]                  # the app answered the page's own navigation; this is the next page
    before, loaded = stored(tr, tr.of("load", page)[0], storage), stored(tr, tr.of("loaded", page)[0], storage)
    assert tr.of("load", page)[0]["begun"] == 185000 and before["mark"]["target"] == HERE
    assert loaded["id"] != before["id"] and loaded["mark"] is None
    assert tr.requests(page)[0]["method"] == "POST" and tr.requests(page)[0]["t"] == 185000 and not tr.of("failed")
    assert world.adds == 2 and tr.of("navigate")[-1]["doc"] == page and tr.of("navigate")[-1]["t"] >= 190000


@needs_node
@STORAGES
@pytest.mark.parametrize("perf", ["none", "nan", "early"])
def test_a_navigation_start_that_cannot_be_read_shows_retry(runner, wake, storage, perf):
    world = World([(0, {"phase": "asleep"}), (5000, {"phase": "starting", "served": 1}), (30000, {"phase": "awake"})],
                  navigations=[{"to": "page", "lag": 1000, "perf": perf}])
    tr = trace(runner, wake, world, storage)
    assert [(f["doc"], f["t"]) for f in tr.of("failed")] == [(2, 31000)] and not tr.requests(2)


@needs_node
@STORAGES
def test_a_mark_of_another_target_is_not_honoured(runner, wake, storage):
    world = World([(0, {"phase": "asleep"}), (5000, {"phase": "starting", "served": 1}), (30000, {"phase": "awake"})],
                  navigations=[{"to": "page", "lag": 35000, "path": "/elsewhere", "search": ""}])
    tr = trace(runner, wake, world, storage)
    assert stored(tr, tr.of("loaded", 2)[0], storage)["id"] != stored(tr, tr.of("load", 2)[0], storage)["id"]
    assert tr.requests(2)[0]["method"] == "POST"


@needs_node
@STORAGES
@pytest.mark.parametrize("own", [False, True])
def test_a_mark_is_honoured_only_for_its_own_attempt(runner, wake, storage, own):
    t0 = 1731250000000
    attempt = {"id": "a" * 16, "start": t0 - 100000, "seen": t0 - 60000, "reloads": 1, "lastReload": t0 - 1000,
               "episode": 0, "asked": True, "askedAt": t0 - 90000,
               "mark": {"id": "a" * 16 if own else "b" * 16, "target": HERE, "at": t0 - 1000}}
    preset = {"preset_storage": {KEY: json.dumps(attempt)}} if storage == "session" else \
        {"preset_name": "testrobin-wake:" + json.dumps(attempt)}
    world = World([(0, {"phase": "starting", "served": 1})])
    tr = trace(runner, wake, world, storage, end_ms=20000, **preset)
    loaded = stored(tr, tr.of("loaded", 1)[0], storage)
    assert (loaded["id"] == "a" * 16) is own and loaded["mark"] is None
    assert tr.requests()[0]["method"] == ("GET" if own else "POST")


# --- Retry (4.3) ----------------------------------------------------------------------------------------------------

@needs_node
@STORAGES
def test_retry_starts_a_new_attempt_by_a_fresh_get_of_the_visitors_address(runner, wake, storage):
    world = World([(0, {"phase": "asleep"})])
    tr = trace(runner, wake, world, storage, clicks=[{"at": 190000}], end_ms=200000)
    assert [f["t"] for f in tr.of("failed")] == [180000] and tr.of("click")[0]["t"] == 190000
    nav = tr.of("navigate")
    assert [(n["t"], n["url"]) for n in nav] == [(190000, HERE)]
    load2 = tr.of("load", 2)[0]
    assert load2["stored"] is None and not load2["name"].startswith("testrobin-wake:")     # the attempt and its mark cleared
    assert tr.requests(2)[0]["method"] == "POST" and stored(tr, tr.of("loaded", 2)[0], storage)["start"] == 1731250000000 + 190300


# --- the local mock --------------------------------------------------------------------------------------------------

@pytest.fixture
def mock():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, str(MOCK), "--port", str(port), "--wake", "60"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/_mock/stats", timeout=1).read()
            break
        except OSError:
            time.sleep(0.05)
    yield base
    proc.terminate()
    proc.wait(timeout=5)


def post(base, headers=None, data=b""):
    request = urllib.request.Request(base + "/_wake", data=data, method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_the_mock_refuses_a_wrong_hash_and_counts_only_the_pages_body(mock):
    assert post(mock)[0] == 403                                                  # no hash
    assert post(mock, {"x-amz-content-sha256": "0" * 64}, BODY)[0] == 403       # not the body's own
    other = b'{"wake": "page"}'
    status, answer = post(mock, {"x-amz-content-sha256": hashlib.sha256(other).hexdigest()}, other)
    assert status == 202 and answer["asked"] is False
    stats = json.loads(urllib.request.urlopen(mock + "/_mock/stats", timeout=5).read())
    assert stats["posts"] == 1 and stats["wakes"] == 0
    status, answer = post(mock, {"x-amz-content-sha256": HASH, "content-type": "application/json"}, BODY)
    assert status == 202 and answer["asked"] is True and answer["state"] == "waking"
    stats = json.loads(urllib.request.urlopen(mock + "/_mock/stats", timeout=5).read())
    assert stats["posts"] == 2 and stats["wakes"] == 1


def test_an_original_form_post_is_answered_as_its_get_and_kept_apart(mock):
    """TC-REQ-594-89's original form POST meets the waking document, and the mock keeps it apart
    from the wake's POSTs, so a browser check can see that entry and Retry ask with GET and never send it again."""
    request = urllib.request.Request(mock + "/runs/new?x=1", data=b"name=a", method="POST",
                                     headers={"content-type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, timeout=5) as r:
        assert r.status == 200 and r.read() == PAGE.read_bytes() and r.headers["Cache-Control"] == "no-store"
    with urllib.request.urlopen(mock + "/runs/new?x=1", timeout=5) as r:
        assert r.status == 200 and r.read() == PAGE.read_bytes()
    stats = json.loads(urllib.request.urlopen(mock + "/_mock/stats", timeout=5).read())
    assert stats["original_posts"] == 1 and stats["original_paths"] == ["/runs/new?x=1"] and stats["posts"] == 0 and stats["wakes"] == 0
    request = urllib.request.Request(mock + "/_other", data=b"", method="POST")
    try:
        urllib.request.urlopen(request, timeout=5)
        raise AssertionError("a POST to another control path was answered")
    except urllib.error.HTTPError as e:
        assert e.code == 404
