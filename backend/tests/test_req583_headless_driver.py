"""REQ-583: unit tests for the in-process headless Playwright driver.

These verify the driver satisfies the EXACT message contract the engine
(agent_orchestrator) expects from the extension — without launching a real
browser (a mock Playwright page stands in). The live end-to-end demo run is
the separate integration proof (TC-REQ-583 live).

Contract under test (per REQ-583):
  * each command maps to the correct reply type, echoing the command's `step`;
  * payload is under a `data` key (engine reads msg['data'] via _wait_for_message);
  * coordinates are passed through unchanged (engine already ran _to_css);
  * screenshot_result carries a PNG data-URL + a viewport with devicePixelRatio;
  * navigate is handled via the execute_action envelope (not a top-level type);
  * type_at (0,0) is the focus-only sentinel — no click;
  * scroll reports an honest `changed` flag;
  * a dispatch failure still enqueues a reply (the engine never hangs).
"""

import asyncio
import types

import pytest

from backend.headless_driver import HeadlessDriver


# --- mock Playwright page -------------------------------------------------

class _Mouse:
    def __init__(self, calls):
        self._calls = calls

    async def click(self, x, y):
        self._calls.append(("click", x, y))

    async def move(self, x, y):
        self._calls.append(("move", x, y))

    async def wheel(self, dx, dy):
        self._calls.append(("wheel", dx, dy))


class _Keyboard:
    def __init__(self, calls):
        self._calls = calls

    async def type(self, text):
        self._calls.append(("type", text))

    async def press(self, key):
        self._calls.append(("press", key))


@pytest.fixture(autouse=True)
def isolated_browser_reservations(monkeypatch):
    # Protocol-only tests construct drivers without starting/stopping Chromium.
    # REQ-606 makes admission consult RESERVED, so each fixture owns its own set.
    import backend.headless_driver as hd
    monkeypatch.setattr(hd, "RESERVED", set())


class MockPage:
    def __init__(self, *, screenshot_bytes=b"\x89PNG\r\n\x1a\nMOCKDATA",
                 viewport=None, scroll_result=None, screenshot_exc=None,
                 wheel_moves=False, has_password=False,
                 url="https://docs.google.com/forms/d/e/X/viewform"):
        self._has_password = has_password  # REQ-586 login-probe DOM result
        self.calls = []
        self.mouse = _Mouse(self.calls)
        self.keyboard = _Keyboard(self.calls)
        self.goto_calls = []
        self.url = url
        self._png = screenshot_bytes
        self._screenshot_exc = screenshot_exc
        self._wheel_moves = wheel_moves     # does the wheel fallback move the window?
        self._pos_calls = 0                 # counts window-scroll-position probes
        self._viewport = viewport or {
            "width": 1280, "height": 1024, "scrollX": 0, "scrollY": 0,
            "pageWidth": 1280, "pageHeight": 4000, "devicePixelRatio": 1,
            "visualViewport": None,
        }
        self._scroll_result = scroll_result or {
            "changed": True, "method": "window", "scrollX": 0, "scrollY": 768,
            "deltaX": 0, "deltaY": 768,
        }

    def set_default_timeout(self, ms):
        pass

    async def screenshot(self, **kwargs):
        self.calls.append(("screenshot", kwargs))
        if self._screenshot_exc is not None:
            raise self._screenshot_exc
        return self._png

    async def evaluate(self, js, arg=None):
        self.calls.append(("evaluate", arg))
        if "elementsFromPoint" in js:          # _SCROLL_JS cascade
            return dict(self._scroll_result)
        if "devicePixelRatio" in js:           # _VIEWPORT_JS
            return dict(self._viewport)
        if "password" in js:                   # REQ-586 login-wall probe
            return self._has_password
        # window-scroll-position probe (wheel-fallback before/after). The 2nd
        # call (after the wheel) reflects movement only if wheel_moves=True.
        self._pos_calls += 1
        if self._wheel_moves and self._pos_calls >= 2:
            return {"x": 0, "y": 800}
        return {"x": 0, "y": 0}

    async def goto(self, url, **kwargs):
        self.goto_calls.append((url, kwargs))
        return None

    async def wait_for_timeout(self, ms):
        self.calls.append(("wait", ms))


def _driver(page):
    d = HeadlessDriver(run_id="t")
    d.page = page
    return d


def _send(driver, message):
    """Run one ws_send to completion and return the single enqueued reply (or None)."""
    asyncio.run(driver.ws_send(message))
    if driver.queue.empty():
        return None
    return driver.queue.get_nowait()


# --- tests ----------------------------------------------------------------

def test_take_screenshot_reply_shape_and_step_echo():
    d = _driver(MockPage())
    reply = _send(d, {"type": "take_screenshot", "step": 4242, "keep_marker": False})
    assert reply["type"] == "screenshot_result"
    assert reply["step"] == 4242                      # exact step echo (non-contiguous counter)
    data = reply["data"]
    assert data["screenshot"].startswith("data:image/png;base64,")
    vp = data["viewport"]
    assert vp["width"] == 1280 and vp["height"] == 1024
    assert vp["devicePixelRatio"] == 1               # DPR=1 => _to_css identity


def test_click_passes_css_coords_through_unchanged():
    page = MockPage()
    d = _driver(page)
    reply = _send(d, {"type": "click_at", "step": 7, "x": 640, "y": 512})
    assert reply["type"] == "action_result" and reply["step"] == 7
    assert reply["data"]["status"] == "done"          # literal 'done' (REQ-035 keys on it)
    # coords dispatched as-is, NO re-scaling
    assert ("click", 640, 512) in page.calls


def test_type_clicks_then_types_text():
    page = MockPage()
    d = _driver(page)
    reply = _send(d, {"type": "type_at", "step": 9, "x": 100, "y": 200, "value": "Not applicable"})
    assert reply["data"]["status"] == "done"
    assert ("click", 100, 200) in page.calls
    assert ("type", "Not applicable") in page.calls


def test_type_focus_only_sentinel_does_not_click():
    page = MockPage()
    d = _driver(page)
    _send(d, {"type": "type_at", "step": 3, "x": 0, "y": 0, "value": "hello"})
    assert not any(c[0] == "click" for c in page.calls)   # (0,0) = focus-only, no click
    assert ("type", "hello") in page.calls


def test_type_special_key_token_pressed_not_typed():
    page = MockPage()
    d = _driver(page)
    _send(d, {"type": "type_at", "step": 1, "x": 0, "y": 0, "value": "Enter"})
    assert ("press", "Enter") in page.calls
    assert not any(c[0] == "type" for c in page.calls)


def test_type_coerces_non_string_value():
    # A numeric model value must be str()-coerced (Playwright needs a
    # str), matching the extension's JS DOM coercion — not crash the step.
    page = MockPage()
    d = _driver(page)
    reply = _send(d, {"type": "type_at", "step": 1, "x": 0, "y": 0, "value": 123})
    assert ("type", "123") in page.calls
    assert reply["data"]["status"] == "done"


def test_navigate_via_execute_action_envelope():
    page = MockPage(url="https://docs.google.com/forms/d/e/X/viewform")
    d = _driver(page)
    reply = _send(d, {"type": "execute_action", "step": 1,
                      "action": {"action_type": "navigate",
                                 "target": "https://forms.gle/abc"}})
    assert reply["type"] == "action_result"
    assert reply["data"]["status"] == "done"
    assert reply["data"]["action_type"] == "navigate"
    assert page.goto_calls and page.goto_calls[0][0] == "https://forms.gle/abc"


def test_execute_action_unsupported_type_fails_cleanly():
    d = _driver(MockPage())
    reply = _send(d, {"type": "execute_action", "step": 1,
                      "action": {"action_type": "frobnicate", "target": "x"}})
    assert reply["data"]["status"] == "failed"


def test_ssrf_guard_blocks_internal_targets():
    # REQ-584: metadata / loopback / private / link-local / unparseable -> blocked.
    from backend.headless_driver import is_blocked_navigation
    for blocked in ("http://169.254.169.254/computeMetadata/v1/",
                    "http://2852039166/computeMetadata/v1/",  # Decimal-IP bypass
                    "http://0xA9FEA9FE/",                     # hex-IP bypass
                    "http://2130706433/",                     # decimal for 127.0.0.1
                    "http://[::ffff:169.254.169.254]/",       # IPv4-mapped IPv6
                    "http://metadata.google.internal/token",
                    "http://localhost:8080/", "http://127.0.0.1/",
                    "http://10.0.0.5/", "http://192.168.1.1/", "http://[::1]/",
                    "http://svc.internal/", "not a url"):
        assert is_blocked_navigation(blocked) is True, blocked
    for allowed in ("https://docs.google.com/forms/d/e/X/viewform",
                    "https://forms.gle/abc"):
        assert is_blocked_navigation(allowed) is False, allowed


def test_ssrf_guard_blocks_navigate_in_driver():
    page = MockPage()
    d = _driver(page)
    reply = _send(d, {"type": "execute_action", "step": 3,
                      "action": {"action_type": "navigate",
                                 "target": "http://169.254.169.254/computeMetadata/v1/"}})
    assert reply["data"]["status"] == "failed"
    assert "blocked" in reply["data"]["error"].lower()
    assert not page.goto_calls   # goto() never reached


def test_scroll_down_uses_075_viewport_and_reports_changed():
    page = MockPage()
    d = _driver(page)
    reply = _send(d, {"type": "scroll_viewport", "step": 5, "direction": "down"})
    assert reply["type"] == "scroll_result" and reply["step"] == 5
    assert reply["data"]["changed"] is True
    assert reply["data"]["method"] == "window"
    # the cascade evaluate received dy = round(1024 * 0.75) = 768, dx = 0
    cascade_args = [c[1] for c in page.calls if c[0] == "evaluate" and isinstance(c[1], dict)]
    assert cascade_args and cascade_args[0]["dy"] == 768 and cascade_args[0]["dx"] == 0


def test_scroll_wheel_fallback_reports_honest_false_when_nothing_moves():
    # window + container both fail AND the wheel doesn't move the window:
    # constraint #5 — must report changed=False / method=none (NOT a false "scrolled").
    page = MockPage(scroll_result={"changed": False, "method": "none",
                                   "scrollX": 0, "scrollY": 0, "deltaX": 0, "deltaY": 0},
                    wheel_moves=False)
    d = _driver(page)
    reply = _send(d, {"type": "scroll_viewport", "step": 2, "direction": "down"})
    assert any(c[0] == "wheel" for c in page.calls)   # the wheel fallback was attempted
    assert reply["data"]["changed"] is False          # but honestly reports no movement
    assert reply["data"]["method"] == "none"


def test_scroll_wheel_fallback_reports_changed_when_window_moves():
    page = MockPage(scroll_result={"changed": False, "method": "none",
                                   "scrollX": 0, "scrollY": 0, "deltaX": 0, "deltaY": 0},
                    wheel_moves=True)
    d = _driver(page)
    reply = _send(d, {"type": "scroll_viewport", "step": 2, "direction": "down"})
    assert any(c[0] == "wheel" for c in page.calls)
    assert reply["data"]["changed"] is True
    assert reply["data"]["method"] == "wheel"


def test_show_marker_acks_without_drawing():
    page = MockPage()
    d = _driver(page)
    reply = _send(d, {"type": "show_marker", "step": 8, "x": 10, "y": 20})
    assert reply["type"] == "marker_result" and reply["data"]["ok"] is True
    # headless draws nothing (AI frames stay clean): no page interaction
    assert page.calls == []


def test_start_and_finish_run_enqueue_no_reply():
    d = _driver(MockPage())
    assert _send(d, {"type": "start_run", "run_id": "r"}) is None
    assert _send(d, {"type": "finish_run", "summary": "done"}) is None


def test_screenshot_failure_still_replies_so_engine_never_hangs():
    page = MockPage(screenshot_exc=RuntimeError("boom"))
    d = _driver(page)
    reply = _send(d, {"type": "take_screenshot", "step": 11})
    assert reply["type"] == "screenshot_result" and reply["step"] == 11
    assert reply["data"]["screenshot"] is None
    assert "boom" in reply["data"]["error"]


def test_click_failure_replies_failed_status():
    page = MockPage()

    async def _boom(x, y):
        raise RuntimeError("click exploded")
    page.mouse.click = _boom
    d = _driver(page)
    reply = _send(d, {"type": "click_at", "step": 6, "x": 1, "y": 2})
    assert reply["type"] == "action_result"
    assert reply["data"]["status"] == "failed"


def test_reply_envelope_has_source_content_for_shape_parity():
    d = _driver(MockPage())
    reply = _send(d, {"type": "click_at", "step": 1, "x": 5, "y": 5})
    assert reply.get("source") == "content"


# --- partial-start teardown (no zombie Chromium) --------------------------

class _FakePWInstance:
    def __init__(self):
        self.stopped = False
        self.chromium = self

    async def launch(self, **kwargs):
        raise RuntimeError("launch boom")   # fail AFTER playwright started

    async def stop(self):
        self.stopped = True


class _FakeAsyncPlaywright:
    def __init__(self):
        self.inst = _FakePWInstance()

    async def start(self):
        return self.inst


def test_start_failure_tears_down_and_reraises(monkeypatch):
    import playwright.async_api as pwapi
    fake = _FakeAsyncPlaywright()
    monkeypatch.setattr(pwapi, "async_playwright", lambda: fake)
    d = HeadlessDriver(run_id="t")
    with pytest.raises(RuntimeError, match="launch boom"):
        asyncio.run(d.start())
    # the partially-started playwright was stopped -> no leaked Chromium
    assert fake.inst.stopped is True


# --- main.py start_run headless route (gate bypass + driver binding) ------

class _FakeDriver:
    instances = []

    def __init__(self, run_id=""):
        self.run_id = run_id
        self.queue = asyncio.Queue()
        self.started = False
        self.stopped = False
        _FakeDriver.instances.append(self)

    async def start(self):
        self.started = True
        return self

    async def stop(self):
        self.stopped = True

    async def ws_send(self, message):
        pass


def test_start_run_headless_bypasses_gate_and_binds_driver(monkeypatch):
    import backend.main as m
    import backend.headless_driver as hd

    captured = {}

    async def fake_agent_execute_run(run, ws_send, queue, on_step_complete=None):
        captured["ws_send"] = ws_send
        captured["queue"] = queue

    fake_user = types.SimpleNamespace(id="u", org_id="o")
    monkeypatch.setenv("HEADLESS_ENABLED", "true")      # Capability must be enabled
    monkeypatch.setattr(m, "agent_execute_run", fake_agent_execute_run)
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: fake_user)
    _FakeDriver.instances.clear()
    # Patch the SOURCE module — start_run imports HeadlessDriver
    # lazily INSIDE the function (`from backend.headless_driver import ...`), so
    # the name resolves from backend.headless_driver at call time. If that import
    # is ever hoisted to main.py top level, switch the patch target to backend.main.
    monkeypatch.setattr(hd, "HeadlessDriver", _FakeDriver)
    m.active_connections.pop("no-such-session", None)   # ensure NOT connected

    req = m.StartRunRequest(session_id="no-such-session", headless=True,
                            steps=[{"intent": "x"}], script_text="do x")

    async def run_it():
        resp = await m.start_run(req, authorization=None)
        for _ in range(200):                            # let the bg task invoke the engine
            if "ws_send" in captured:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)                        # let the task's finally run stop()
        return resp

    resp = asyncio.run(run_it())
    assert "error" not in resp                          # gate bypassed (no "No session connected")
    assert resp.get("status") == "started"
    assert "ws_send" in captured                        # engine invoked with the headless transport
    assert isinstance(captured["queue"], asyncio.Queue)  # bound to the driver's own queue
    drv = _FakeDriver.instances[-1]
    assert drv.started is True                           # Launched inside the task
    assert drv.stopped is True                           # and torn down by the task's finally


def test_start_run_headless_start_failure_marks_run_aborted(monkeypatch):
    # A start() failure in the bg task must transition the run to a
    # terminal ABORTED state (not hang in "running") AND still tear the driver
    # down — never invoking the engine.
    import backend.main as m
    import backend.headless_driver as hd
    from backend.orchestrator import RunStatus

    captured = {}
    created = {}

    async def fake_agent_execute_run(run, ws_send, queue, on_step_complete=None):
        captured["called"] = True

    class _FailingDriver(_FakeDriver):
        async def start(self):
            raise RuntimeError("no chromium")

    real_run = m.ExecutionRun

    def _recording_run(*a, **k):
        r = real_run(*a, **k)
        created["run"] = r
        return r

    fake_user = types.SimpleNamespace(id="u", org_id="o")
    monkeypatch.setenv("HEADLESS_ENABLED", "true")
    monkeypatch.setattr(m, "agent_execute_run", fake_agent_execute_run)
    monkeypatch.setattr(m, "ExecutionRun", _recording_run)
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: fake_user)
    _FakeDriver.instances.clear()
    monkeypatch.setattr(hd, "HeadlessDriver", _FailingDriver)
    m.active_connections.pop("no-such-session", None)

    req = m.StartRunRequest(session_id="no-such-session", headless=True,
                            steps=[{"intent": "x"}], script_text="do x")

    async def run_it():
        resp = await m.start_run(req, authorization=None)
        for _ in range(200):
            r = created.get("run")
            if r is not None and r.status == RunStatus.ABORTED:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.03)
        return resp

    resp = asyncio.run(run_it())
    assert resp.get("status") == "started"               # returns before the async failure
    assert "called" not in captured                      # engine never invoked (start failed first)
    assert created["run"].status == RunStatus.ABORTED     # run transitioned to failed, not hung
    assert _FakeDriver.instances[-1].stopped is True      # finally still tore the driver down


def test_a_failed_dashboard_start_leaves_the_browser_free_for_an_agent(monkeypatch):
    # REQ-063/064: a dashboard start whose run row cannot be written fails
    # before its run's task exists, and only that task stops a driver. The browser must stay
    # free: an agent test then starts, and holds the browser from the moment start_run returns.
    import backend.main as m
    import backend.headless_driver as hd
    from backend import agent_runs

    class _Session:
        def add(self, row):
            pass

        def commit(self):
            raise RuntimeError("database down")

        def close(self):
            pass

    async def fake_agent_execute_run(run, ws_send, queue, on_step_complete=None):
        pass

    async def fake_start(self):  # the real driver, without launching Chromium
        return self

    fake_user = types.SimpleNamespace(id="u", org_id="o")
    monkeypatch.setenv("HEADLESS_ENABLED", "true")
    monkeypatch.setattr(m, "agent_execute_run", fake_agent_execute_run)
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: fake_user)
    monkeypatch.setattr("backend.db.use_db", lambda: True)
    monkeypatch.setattr("backend.db.get_db", lambda: iter([_Session()]))
    monkeypatch.setattr("backend.applications.get_application", lambda *a, **k: None)
    monkeypatch.setattr(hd.HeadlessDriver, "start", fake_start)
    before, evidence, held = set(hd.RESERVED), set(m.active_evidence), []

    async def agent_start(steps, title, text, authorization, source):  # as main_backend's start
        out = await m.start_run(m.StartRunRequest(
            session_id="agent-x", steps=steps, title=title, source_file=source,
            script_text=text, headless=True), authorization=authorization)
        held.append(bool(hd.RESERVED - before))  # nothing has awaited since the driver was made
        return out["run_id"]

    runner = agent_runs.Runner(agent_runs.Backend(
        user=lambda: ("o", "Bearer t"), compile=lambda text, title, auth: [{"step_number": 1}],
        start=agent_start, runs={}, evidence={}, reserved=lambda: bool(hd.RESERVED - before)))

    async def go():
        dashboard = m.StartRunRequest(session_id="dash-x", headless=True, app_id="app-1",
                                      steps=[{"intent": "x"}], script_text="do x")
        with pytest.raises(RuntimeError, match="database down"):
            await m.start_run(dashboard, authorization=None)
        free = not runner.busy()
        monkeypatch.setattr("backend.db.use_db", lambda: False)  # the agent half needs no database
        started = await runner.start("Open https://example.com", "after", "mcp")
        for _ in range(200):  # let the agent's run end and stop its driver
            if not hd.RESERVED - before:
                break
            await asyncio.sleep(0.01)
        return free, started, not hd.RESERVED - before

    try:
        free, (run_id, steps), released = asyncio.run(go())
    finally:  # never leave a driver or a record behind for later tests
        for d in hd.RESERVED - before:
            hd.RESERVED.discard(d)
        for k in set(m.active_evidence) - evidence:
            m.active_evidence.pop(k, None)
    assert free, "a failed dashboard start must not leave TestRobin's browser reserved"
    assert run_id and steps == 1
    assert held == [True]  # the agent's start holds the browser as start_run returns
    assert released         # and its run gives it back when it ends


def test_headless_disabled_by_default_is_rejected(monkeypatch):
    import json
    from fastapi.responses import JSONResponse
    import backend.main as m
    fake_user = types.SimpleNamespace(id="u", org_id="o")
    monkeypatch.delenv("HEADLESS_ENABLED", raising=False)   # Not enabled
    monkeypatch.setattr("backend.auth_local.get_current_user", lambda *a, **k: fake_user)
    req = m.StartRunRequest(session_id="x", headless=True, steps=[{"intent": "x"}])
    resp = asyncio.run(m.start_run(req, authorization=None))
    assert isinstance(resp, JSONResponse) and resp.status_code == 403   # 403 security gate
    body = json.loads(resp.body)
    assert "not permitted" in body["error"].lower()
    assert "HEADLESS_ENABLED" not in body["error"]      # No env-var disclosure


def test_stop_is_idempotent():
    class _Closeable:
        def __init__(self):
            self.closes = 0

        async def close(self):
            self.closes += 1

    d = HeadlessDriver(run_id="t")
    ctx = _Closeable()
    d._context = ctx
    asyncio.run(d.stop())
    assert ctx.closes == 1 and d._context is None          # closed + nulled
    asyncio.run(d.stop())                                  # 2nd call: clean no-op
    assert ctx.closes == 1                                  # not re-closed


# --- REQ-586 No-Silent-Green guardrail ---------------------------------------

def test_ssrf_block_message_names_the_extension():
    # The SSRF block already fails the step loudly; REQ-586 requires it to ALSO
    # name the fix (the extension) so a private/internal target is legible.
    d = _driver(MockPage())
    reply = _send(d, {"type": "execute_action", "step": 1,
                      "action": {"action_type": "navigate",
                                 "target": "http://169.254.169.254/"}})
    assert reply["data"]["status"] == "failed"
    assert "extension" in reply["data"]["error"].lower()


def test_login_probe_fires_on_login_url_path():
    d = _driver(MockPage(url="https://app.acme.com/login?next=/dashboard"))
    _send(d, {"type": "take_screenshot", "step": 1, "keep_marker": False})
    assert d.login_reason is not None and "login" in d.login_reason.lower()


def test_login_probe_fires_on_visible_password_field():
    d = _driver(MockPage(url="https://app.acme.com/welcome", has_password=True))
    _send(d, {"type": "take_screenshot", "step": 1, "keep_marker": False})
    assert d.login_reason is not None and "password" in d.login_reason.lower()


def test_no_login_reason_on_a_clean_public_page():
    # default MockPage url is a public Google Form with no password field
    d = _driver(MockPage())
    _send(d, {"type": "take_screenshot", "step": 1, "keep_marker": False})
    assert d.login_reason is None


def test_login_reason_is_sticky_first_signal_wins():
    page = MockPage(url="https://app.acme.com/login")
    d = _driver(page)
    _send(d, {"type": "take_screenshot", "step": 1})
    first = d.login_reason
    page.url = "https://app.acme.com/dashboard"     # a later, clean frame
    _send(d, {"type": "take_screenshot", "step": 2})
    assert d.login_reason == first and first is not None   # not cleared/overwritten


def test_dialog_listener_records_wall_and_dedups():
    d = _driver(MockPage())

    class _Dialog:
        type = "confirm"
        async def dismiss(self):
            return None

    async def _fire():
        d._on_dialog(_Dialog())
        d._on_dialog(_Dialog())          # same kind twice
        await asyncio.sleep(0)           # let the scheduled dismiss run

    asyncio.run(_fire())
    assert len(d.walls) == 1 and "dialog" in d.walls[0].lower()   # de-duplicated


def test_walls_property_dedups_preserving_order():
    d = _driver(MockPage())
    d._walls = ["a popup opened", "a dialog appeared", "a popup opened"]
    assert d.walls == ["a popup opened", "a dialog appeared"]


# --- REQ-586: the load-bearing run-level warning surfacing logic ---

def test_build_run_warnings_login_and_walls():
    from backend.headless_driver import build_run_warnings, EXT_HINT
    out = build_run_warnings(
        "the page shows a visible password field",
        ["a popup / new browser tab opened", "a popup / new browser tab opened",
         "a native browser dialog ('confirm') appeared"])
    assert out[0]["type"] == "login_wall" and "password" in out[0]["text"]
    walls = [w for w in out if w["type"] == "headless_wall"]
    assert len(walls) == 2                                   # de-duplicated
    assert all(EXT_HINT in w["text"] for w in out)           # every note names the fix


def test_build_run_warnings_empty_when_clean():
    from backend.headless_driver import build_run_warnings
    assert build_run_warnings(None, []) == []
    assert build_run_warnings(None, None) == []              # None walls is safe


def test_build_run_warnings_login_fires_without_walls():
    from backend.headless_driver import build_run_warnings
    out = build_run_warnings("the page URL looks like a login/auth page (x)", [])
    assert len(out) == 1 and out[0]["type"] == "login_wall"


# --- REQ-586: defensive surfacing + URL-token redaction ---

def test_surface_run_warnings_appends_login_and_walls():
    from backend.headless_driver import surface_run_warnings

    class _Run:
        pass
    r = _Run()
    r.warnings = []
    surface_run_warnings(r, "the page shows a visible password field",
                         ["a popup / new browser tab opened"])
    types = [w["type"] for w in r.warnings]
    assert "login_wall" in types and "headless_wall" in types


def test_surface_run_warnings_fallback_on_builder_error(monkeypatch):
    import backend.headless_driver as hd

    def _boom(*a, **k):
        raise ValueError("boom")
    monkeypatch.setattr(hd, "build_run_warnings", _boom)

    class _Run:
        pass
    r = _Run()
    r.warnings = []
    hd.surface_run_warnings(r, "x", ["y"])           # must NOT raise
    assert len(r.warnings) == 1 and r.warnings[0]["type"] == "guardrail_error"


def test_surface_run_warnings_defensive_when_no_warnings_list():
    # a run rehydrated without a warnings list must not crash finalize
    from backend.headless_driver import surface_run_warnings

    class _Run:
        pass
    r = _Run()                                        # no .warnings attribute
    surface_run_warnings(r, "the page URL looks like a login/auth page (x)", None)
    assert isinstance(r.warnings, list) and r.warnings[0]["type"] == "login_wall"


def test_login_probe_strips_url_query_and_fragment():
    # The login warning must never carry query/fragment tokens
    d = _driver(MockPage(
        url="https://app.acme.com/login?next=/x&code=SECRETTOKEN#id_token=ABC123"))
    _send(d, {"type": "take_screenshot", "step": 1})
    assert d.login_reason is not None
    assert "SECRETTOKEN" not in d.login_reason
    assert "code=" not in d.login_reason and "next=" not in d.login_reason
    assert "id_token" not in d.login_reason
    assert "app.acme.com/login" in d.login_reason     # host + path retained


# --- REQ-586: basic-auth redaction + dedup-on-append ---

def test_login_probe_strips_basic_auth_userinfo():
    # User:pass@ (basic auth) must not leak — hostname, not netloc
    d = _driver(MockPage(url="https://alice:hunter2@app.acme.com/login"))
    _send(d, {"type": "take_screenshot", "step": 1})
    assert d.login_reason is not None
    assert "hunter2" not in d.login_reason and "alice" not in d.login_reason
    assert "app.acme.com/login" in d.login_reason


def test_add_wall_dedups_on_append():
    # _walls is capped at one entry per distinct wall, on append
    d = _driver(MockPage())
    d._add_wall("a popup / new browser tab opened")
    d._add_wall("a popup / new browser tab opened")     # duplicate
    d._add_wall("a file download was triggered")
    assert d._walls == ["a popup / new browser tab opened",
                        "a file download was triggered"]


# --- REQ-586: run-model serialization + segment-matched login probe ---

def test_executionrun_to_dict_serializes_warnings_and_headless():
    from backend.orchestrator import ExecutionRun
    r = ExecutionRun("r", "s", [{}])
    r.warnings.append({"type": "login_wall", "text": "x"})
    r.headless = True
    d = r.to_dict()
    assert d["warnings"][0]["type"] == "login_wall" and d["headless"] is True


def test_executionrun_to_dict_safe_when_new_attrs_missing():
    # A run rehydrated bypassing __init__ lacks the newer attrs;
    # to_dict must not raise AttributeError (it would crash the history view).
    from backend.orchestrator import ExecutionRun
    r = ExecutionRun("r", "s", [{}])
    del r.warnings
    del r.headless
    d = r.to_dict()                                  # must NOT raise
    assert d["warnings"] == [] and d["headless"] is False


def test_login_probe_no_false_fire_on_authors_path():
    # Segment match — /authors/ must NOT trip the bare "auth" check
    d = _driver(MockPage(url="https://blog.acme.com/authors/jane-doe"))
    _send(d, {"type": "take_screenshot", "step": 1})
    assert d.login_reason is None


def test_login_probe_fires_on_auth_path_segment():
    d = _driver(MockPage(url="https://id.acme.com/auth/realms/master"))
    _send(d, {"type": "take_screenshot", "step": 1})
    assert d.login_reason is not None and "login/auth" in d.login_reason
