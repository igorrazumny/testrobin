"""REQ-583: in-process HEADLESS execution driver (extension-free).

A drop-in alternate execution transport for ``agent_execute_run``. The engine
(``backend.agent_orchestrator.agent_execute_run``) talks to "the browser" only
through two injected objects:

  * an async ``ws_send(message: dict)`` callable, and
  * an ``asyncio.Queue`` it drains via ``_wait_for_message((type, step) -> data)``.

The Chrome extension is ONE implementation of that contract (over a real
WebSocket). ``HeadlessDriver`` is a SECOND implementation, backed by an
in-process Playwright Chromium page. The engine loop, grounding, ``_to_css``,
evidence, SSE, trace and report are all UNCHANGED — they only ever see a
(status string, screenshot b64 + viewport) pair, agnostic to how it was
produced. So this module adds a capability without touching the reasoning loop.

Contract mirrored from ``extension/background.js`` + ``extension/content.js``:

    consume  take_screenshot / click_at / type_at /
             execute_action(action_type=navigate) / scroll_viewport /
             show_marker | hide_marker / start_run / finish_run
    produce  screenshot_result / action_result / scroll_result / marker_result
             — each echoing the command's ``step`` int, payload under ``data``.

Key invariants (REQ-583):
  * Coordinates arrive ALREADY in CSS pixels (the engine ran ``_to_css``) and
    are dispatched as-is — NO re-scaling on the driver side.
  * The page runs at ``device_scale_factor=1`` with a fixed viewport, so the
    screenshot's pixel dims equal the reported CSS viewport dims and the
    engine's ``_to_css`` collapses to the identity transform. This removes the
    managed-Chrome DPR-variance class (REQ-567) by construction.
  * Replies are enqueued SYNCHRONOUSLY inside ``ws_send`` (every command is a
    unique-``step`` request/response), so the engine's subsequent
    ``_wait_for_message(type, step)`` resolves immediately.
  * ``ws_send`` NEVER raises — a dispatch failure still enqueues a failure
    reply so the engine's wait can resolve instead of hanging.
"""

import asyncio
import base64
import ipaddress
import logging
import socket
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# REQ-586 No-Silent-Green guardrail: a single user-facing pointer to the
# fallback path, reused by every wall message (SSRF block, login wall, popup /
# dialog / download) so the dashboard text stays consistent. The extension runs
# in the user's OWN browser — with their login/session and their network — which
# is the only path that can reach the targets headless structurally cannot.
EXT_HINT = ("To test this, switch to the extension (\"Use my own browser\") — it runs "
            "in your own browser with your login/session and your internal network.")


# REQ-584 SSRF guard: block headless navigation to cloud-metadata / loopback /
# link-local / private (RFC1918) targets so a headless run can't be used to
# exfiltrate internal endpoints (e.g. the GCP metadata server's SA token) via a
# screenshot. This is a DENY-guard, NOT the full URL allow-list that REQ-583
# names as the production control — it removes the catastrophic targets for the
# gated test deploy. Residual (disclosed): it does NOT resolve DNS, so a public
# hostname that resolves to a private IP (DNS-rebinding) is not caught here.
_BLOCKED_HOSTS = {"metadata.google.internal", "metadata", "localhost"}


def _host_to_ip(host: str):
    """Coerce a URL host to an ip_address INCLUDING the alternative IPv4
    encodings a browser accepts (decimal int / hex / octal / partial-dotted)
    that ipaddress.ip_address() rejects — so e.g. http://2852039166/ (==
    169.254.169.254 decimal) cannot bypass the deny-guard. Returns None
    for a real hostname (no DNS resolution is done here)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            # socket.inet_aton handles the legacy IPv4 forms (single decimal,
            # hex 0x, octal 0, partial-dotted) Chromium also resolves.
            ip = ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(host)))
        except OSError:
            return None
    # Unwrap an IPv4-mapped IPv6 literal (::ffff:a.b.c.d) to its embedded v4.
    return getattr(ip, "ipv4_mapped", None) or ip


def is_blocked_navigation(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001 — unparseable -> block
        return True
    if not host:
        return True
    if host in _BLOCKED_HOSTS or host.endswith(".internal"):
        return True
    ip = _host_to_ip(host)
    if ip is None:
        return False  # a real public hostname -> allow (no DNS resolution here)
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local
               or ip.is_reserved or ip.is_multicast or ip.is_unspecified)

# HARDCODED, NOT env-configurable — to strictly enforce REQ-583
# constraint #4's deterministic viewport. A configurable geometry/scroll would
# be a silent escape hatch that alters grounding (DPR-drift immunity depends on
# image dims == CSS viewport dims). These match the extension's popup geometry
# (background.js chrome.windows.create 1280x1024) and content.js
# TR_SCROLL_FRACTION (0.75 viewport overlap) / TR_SCROLL_THRESHOLD_PX (4px).
HEADLESS_VIEWPORT_W = 1280
HEADLESS_VIEWPORT_H = 1024
SCROLL_FRACTION = 0.75
SCROLL_THRESHOLD_PX = 4

# Per-command timeouts kept UNDER the engine's own per-message budgets
# (screenshot 15s, click/type 10s, navigate 30s, scroll 5s in
# agent_orchestrator._execute_tool) so a hung Playwright call fails the command
# cleanly instead of stalling the run inside ``await ws_send``.
SCREENSHOT_TIMEOUT_S = 12
NAVIGATE_TIMEOUT_MS = 28000
ACTION_TIMEOUT_MS = 9000

# Exact-token special keys (mirrors the extension's SPECIAL_KEYS dispatch). Only
# a value that is EXACTLY one of these tokens is pressed as a key; everything
# else is typed as literal text — matching the extension so a value like
# "Not applicable" is never misread as a keypress.
_SPECIAL_KEYS = {
    "enter": "Enter", "tab": "Tab", "escape": "Escape", "esc": "Escape",
    "backspace": "Backspace", "delete": "Delete", "del": "Delete",
    "arrowup": "ArrowUp", "arrowdown": "ArrowDown",
    "arrowleft": "ArrowLeft", "arrowright": "ArrowRight",
}

# Viewport metrics the engine consumes (agent_orchestrator._capture_screenshot
# reads width/height/scrollX/scrollY/devicePixelRatio). pageWidth/pageHeight/
# visualViewport are sent for shape-parity with the extension but ignored.
_VIEWPORT_JS = """
() => ({
  width: window.innerWidth,
  height: window.innerHeight,
  scrollX: Math.round(window.scrollX),
  scrollY: Math.round(window.scrollY),
  pageWidth: document.documentElement.scrollWidth,
  pageHeight: document.documentElement.scrollHeight,
  devicePixelRatio: window.devicePixelRatio,
  visualViewport: null
})
"""

# Faithful port of the extension's scroll CASCADE (content.js _trScrollCascade
# / _trFindScrollContainer / _trIsScrollable): try the WINDOW first; if it did
# not move (>4px), find the topmost nested-overflow container under a 5-point
# probe (center + 4 quarter points) and scroll THAT. Google Forms renders the
# survey in a scroll container that a plain window.scrollBy may not move, which
# is exactly why this cascade exists. Returns an honest {changed, method, ...}.
_SCROLL_JS = """
({dx, dy, threshold}) => {
  const axisV = Math.abs(dy) >= Math.abs(dx);
  const bx = window.scrollX, by = window.scrollY;
  window.scrollBy(dx, dy);
  const winMoved = axisV ? Math.abs(window.scrollY - by) > threshold
                         : Math.abs(window.scrollX - bx) > threshold;
  if (winMoved) {
    return {changed: true, method: 'window',
            scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
            deltaX: window.scrollX - bx, deltaY: window.scrollY - by};
  }
  const vw = window.innerWidth, vh = window.innerHeight;
  const cx = Math.floor(vw / 2), cy = Math.floor(vh / 2);
  const probes = [[cx, cy], [cx, Math.floor(vh * 0.25)], [cx, Math.floor(vh * 0.75)],
                  [Math.floor(vw * 0.25), cy], [Math.floor(vw * 0.75), cy]];
  const scrollable = (el) => {
    if (!el || el === document.documentElement || el === document.body) return false;
    if (el.nodeType !== 1) return false;
    const cs = getComputedStyle(el);
    const o = axisV ? cs.overflowY : cs.overflowX;
    if (o !== 'auto' && o !== 'scroll' && o !== 'overlay') return false;
    if (axisV) {
      if (el.scrollHeight - el.clientHeight <= threshold) return false;
      return dy > 0 ? el.scrollTop + el.clientHeight + threshold < el.scrollHeight
                    : el.scrollTop > threshold;
    }
    if (el.scrollWidth - el.clientWidth <= threshold) return false;
    return dx > 0 ? el.scrollLeft + el.clientWidth + threshold < el.scrollWidth
                  : el.scrollLeft > threshold;
  };
  for (const [px, py] of probes) {
    const stack = document.elementsFromPoint(px, py) || [];
    for (const el of stack) {
      if (!scrollable(el)) continue;
      const cbx = el.scrollLeft, cby = el.scrollTop;
      el.scrollBy(dx, dy);
      const moved = axisV ? Math.abs(el.scrollTop - cby) > threshold
                          : Math.abs(el.scrollLeft - cbx) > threshold;
      if (moved) {
        return {changed: true, method: 'container',
                scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
                deltaX: el.scrollLeft - cbx, deltaY: el.scrollTop - cby};
      }
    }
  }
  return {changed: false, method: 'none',
          scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
          deltaX: 0, deltaY: 0};
}
"""


# REQ-063/064: a headless start reserves TestRobin's one browser from the
# moment its driver exists until the driver is stopped, whichever way in started it (the
# dashboard, MCP or A2A). main.start_run creates the driver right before the run's task,
# after every step that can fail, and awaits nothing before it; that task's
# teardown always stops it. backend.agent_runs reads this so an agent never starts a
# second browser while one is starting or running.
RESERVED: set = set()


def _activity():
    from backend import activity, task_protection
    activity.touch()
    task_protection.changed()  # REQ-594 step 3c: where work starts and ends, the protection follows


class HeadlessDriver:
    """Server-side Playwright transport satisfying the extension's ws contract.

    Lifecycle: ``await start()`` launches Chromium + a fixed-viewport page;
    ``ws_send`` is handed to ``agent_execute_run`` as the send-callable and
    ``queue`` as the receive queue; ``await stop()`` tears the browser down.
    """

    def __init__(self, run_id: str = ""):
        self.run_id = run_id
        self.queue: asyncio.Queue = asyncio.Queue()
        # Viewport is intentionally NOT a constructor parameter — the
        # deterministic 1280x1024 / device_scale_factor=1 geometry IS the
        # invariant (constraint #4). A caller-supplied override would be a silent
        # escape hatch that breaks the image-dims == CSS-viewport-dims identity
        # the whole DPR-drift immunity rests on.
        self.vw = HEADLESS_VIEWPORT_W
        self.vh = HEADLESS_VIEWPORT_H
        self._pw = None
        self._browser = None
        self._context = None
        self.page = None
        # REQ-586 No-Silent-Green guardrail state (read by main.py at finalize
        # and surfaced as loud run-level warnings):
        #   _walls       — structural walls the run hit (popup/dialog/download)
        #   _login_reason — heuristic "this looks like a login wall" signal
        self._walls: list[str] = []
        self._login_reason: str | None = None
        # REQ-586: track fire-and-forget dialog-dismiss tasks so a
        # teardown mid-dialog can cancel them instead of leaking a task that
        # acts on a closing Playwright context.
        self._bg_tasks: set = set()
        RESERVED.add(self)
        _activity()  # REQ-594 clause 5: TestRobin's browser being reserved is work starting

    async def start(self):
        # Imported lazily so this module is importable (and unit-testable with a
        # mock page) in environments without Playwright installed.
        from playwright.async_api import async_playwright
        try:
            self._pw = await async_playwright().start()
            # --no-sandbox / --disable-dev-shm-usage: required under Cloud Run's
            # gVisor sandbox (no user-namespaces, tiny /dev/shm). Harmless locally.
            self._browser = await self._pw.chromium.launch(
                headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            self._context = await self._browser.new_context(
                viewport={"width": self.vw, "height": self.vh},
                device_scale_factor=1)
            self.page = await self._context.new_page()
            self.page.set_default_timeout(ACTION_TIMEOUT_MS)
            # REQ-586 No-Silent-Green guardrail: detect the structural walls a
            # headless browser can't drive so the run is flagged loudly instead
            # of looking like a clean green. Registering a dialog handler
            # DISABLES Playwright's auto-dismiss, so the handler MUST dismiss the
            # dialog itself or the page blocks. popup/download just record — the
            # run-level warning is the point this slice; actually driving them
            # (adopt the popup, save the download) is a later capability slice.
            self.page.on("dialog", self._on_dialog)
            # Listen at the CONTEXT level for new pages — catches
            # target="_blank" tabs and any window.open popup (not just ones the
            # main page spawns). Registered AFTER new_page() so the initial page
            # doesn't self-trigger.
            self._context.on("page", lambda _p: self._add_wall(
                "a popup / new browser tab opened"))
            self.page.on("download", lambda _d: self._add_wall(
                "a file download was triggered"))
        except Exception:
            # A PARTIAL start (e.g. launch succeeds but context/page
            # creation fails) must NOT leak a zombie Chromium. Tear down whatever
            # came up, then re-raise so start_run returns the error. stop() is
            # None-safe and individually guarded, so it's safe on partial state.
            await self.stop()
            raise
        logger.info("REQ-583 headless driver started run=%s viewport=%sx%s dsf=1",
                    self.run_id, self.vw, self.vh)
        return self

    def describe(self):
        """REQ-573 (amended 2026-11-07): the browser as the evidence report names it."""
        version = getattr(self._browser, "version", None) or "unknown version"
        return f"Chromium {version}, viewport {self.vw}x{self.vh}"

    async def stop(self):
        try:
            await self._stop()
        finally:  # the browser is free again, even if the teardown was cancelled
            RESERVED.discard(self)
            _activity()  # REQ-594 clause 5: the idle time starts no earlier than the teardown's end

    async def _stop(self):
        # REQ-586: cancel any pending dialog-dismiss tasks FIRST so a
        # teardown mid-dialog can't leave a task acting on a closing context.
        for t in list(self._bg_tasks):
            t.cancel()
        self._bg_tasks.clear()
        # IDEMPOTENT — null each handle after closing it, so a second
        # call (e.g. the partial-start except path AND the run-finalize finally
        # both calling stop()) is a clean no-op and never re-closes a closed
        # object or spams warnings that would mask a real teardown failure.
        for attr in ("_context", "_browser"):
            closer = getattr(self, attr)
            if closer is None:
                continue
            try:
                await closer.close()
            except Exception as exc:  # noqa: BLE001 — teardown must never raise
                logger.warning("REQ-583 headless %s close failed: %r", attr, exc)
            setattr(self, attr, None)
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception as exc:  # noqa: BLE001
                logger.warning("REQ-583 headless playwright stop failed: %r", exc)
            self._pw = None
        self.page = None
        logger.info("REQ-583 headless driver stopped run=%s", self.run_id)

    # --- REQ-586 No-Silent-Green guardrail surface (read by main.py at finalize) ---

    @property
    def login_reason(self):
        """Heuristic 'this run landed on a login wall' signal, or None. Best-effort
        and may false-fire on an intentional login-page test (a WARNING, never a
        hard fail), so the run is never a quiet green when headless — carrying no
        session — likely tested a login page instead of the real app."""
        return self._login_reason

    @property
    def walls(self):
        """Structural walls (popup/dialog/download) the run hit, de-duplicated
        in first-seen order."""
        return list(dict.fromkeys(self._walls))

    def _add_wall(self, msg: str):
        # Dedup ON APPEND so a misbehaving page (rapidly opening tabs /
        # firing downloads) can't bloat _walls with thousands of duplicates
        # before the run ends. The user-facing set is one entry per distinct wall.
        if msg not in self._walls:
            self._walls.append(msg)

    def _on_dialog(self, dialog):
        # A native alert/confirm/prompt. Record it, then dismiss it ourselves
        # (a registered handler turns OFF Playwright's auto-dismiss). The handler
        # is sync; schedule the async dismiss so a blocking dialog can't hang the
        # page to the per-command timeout.
        try:
            dtype = getattr(dialog, "type", "dialog")
        except Exception:  # noqa: BLE001
            dtype = "dialog"
        self._add_wall(f"a native browser dialog ('{dtype}') appeared")
        try:
            task = asyncio.create_task(self._dismiss_dialog(dialog))
        except RuntimeError:  # no running loop (teardown) — nothing to dismiss
            return
        # Track so stop() can cancel a still-pending dismiss.
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _dismiss_dialog(self, dialog):
        try:
            await dialog.dismiss()
        except Exception as exc:  # noqa: BLE001 — best-effort, never propagate
            logger.warning("REQ-586 dialog dismiss failed: %r", exc)

    def _reply(self, msg_type: str, step, data: dict):
        # source:'content' mirrors the extension's reply envelope (cosmetic
        # backend-side; main.py routes purely by type+step).
        self.queue.put_nowait(
            {"source": "content", "type": msg_type, "step": step, "data": data})

    async def ws_send(self, message: dict):
        """The async send-callable the engine awaits. Dispatches the command
        against Playwright and enqueues the matching ``*_result`` (echoing the
        same ``step``) for every message the engine awaits a reply for.

        Never raises: a dispatch failure enqueues a failure reply so the
        engine's ``_wait_for_message`` resolves instead of hanging.
        """
        mtype = message.get("type")
        step = message.get("step")
        try:
            if mtype == "take_screenshot":
                self._reply("screenshot_result", step, await self._screenshot())
            elif mtype == "click_at":
                self._reply("action_result", step, await self._click(message))
            elif mtype == "type_at":
                self._reply("action_result", step, await self._type(message))
            elif mtype == "execute_action":
                self._reply("action_result", step, await self._execute_action(message))
            elif mtype == "scroll_viewport":
                self._reply("scroll_result", step, await self._scroll(message))
            elif mtype in ("show_marker", "hide_marker"):
                # Cosmetic in the extension (a dashed ring for a watching user).
                # Headless has no viewer; ack so the engine's 3s marker wait
                # doesn't burn, and DON'T draw anything (AI frames stay clean).
                self._reply("marker_result", step, {"kind": mtype, "ok": True})
            elif mtype in ("start_run", "finish_run"):
                # Lifecycle only — the engine awaits no reply (the page is
                # created in start() / torn down in stop()).
                pass
            else:
                logger.warning("REQ-583 headless: unhandled message type %r", mtype)
        except Exception as exc:  # noqa: BLE001 — must reply, never propagate
            logger.error("REQ-583 headless dispatch failed type=%s step=%s: %r",
                         mtype, step, exc)
            self._reply_failure(mtype, step, exc)

    def _reply_failure(self, mtype, step, exc):
        if mtype == "take_screenshot":
            self._reply("screenshot_result", step,
                        {"error": str(exc), "screenshot": None, "viewport": {}})
        elif mtype in ("click_at", "type_at", "execute_action"):
            self._reply("action_result", step, {"status": "failed", "error": str(exc)})
        elif mtype == "scroll_viewport":
            self._reply("scroll_result", step,
                        {"changed": False, "method": "none", "error": str(exc)})
        elif mtype in ("show_marker", "hide_marker"):
            self._reply("marker_result", step, {"kind": mtype, "ok": False, "error": str(exc)})

    # --- command handlers (each returns the reply `data` dict) ---

    async def _screenshot(self) -> dict:
        # caret defaults to "hide" + animations disabled => stabler frames than
        # the extension's CDP capture (helps the REQ-570 frame-stability gate).
        png = await asyncio.wait_for(
            self.page.screenshot(type="png", animations="disabled"),
            timeout=SCREENSHOT_TIMEOUT_S)
        vp = await self.page.evaluate(_VIEWPORT_JS)
        # REQ-586 login-wall heuristic: a headless run carries NONE of the user's
        # session, so a public target behind auth lands on a login page and would
        # otherwise report green having tested nothing. Probe each frame (until a
        # signal is seen) for a login-ish URL path or a visible password field;
        # main.py turns this into a loud run-level warning. Best-effort: it may
        # false-fire on an intentional login-page test (hence a WARNING, not a
        # fail) — far better than a silent green on an un-tested authed app.
        if self._login_reason is None:
            try:
                parsed = urlparse(self.page.url)
                path = (parsed.path or "").lower()
                # Surface scheme+host+path ONLY — never the
                # query or fragment (which on auth/SSO/reset redirects routinely
                # carry tokens: ?next=, code=, id_token=, state=) AND never the
                # userinfo (use hostname, NOT netloc, so basic-auth user:pass@
                # can't leak). This warning is persisted + broadcast over SSE.
                _host = parsed.hostname or ""
                if parsed.port:
                    _host = f"{_host}:{parsed.port}"
                safe_url = (f"{parsed.scheme}://{_host}{parsed.path}"
                            if parsed.scheme and _host else (parsed.path or "(page)"))
                # Match path SEGMENTS, not substrings, so /authors/
                # and /oauth/callback don't false-fire on a bare "/auth".
                segs = {s for s in path.split("/") if s}
                if segs & {"login", "signin", "sign-in", "log-in", "auth", "sso"}:
                    self._login_reason = f"the page URL looks like a login/auth page ({safe_url})"
                elif await self.page.evaluate(
                        # Require a VISIBLE password field (offset size > 0),
                        # so a hidden signup/settings modal doesn't false-fire.
                        '() => { const e = document.querySelector(\'input[type="password"]\');'
                        ' return !!(e && e.offsetWidth > 0 && e.offsetHeight > 0); }'):
                    self._login_reason = "the page shows a visible password field"
            except Exception as exc:  # noqa: BLE001 — a probe failure must not break capture
                logger.debug("REQ-586 login probe skipped: %r", exc)
        b64 = base64.b64encode(png).decode("ascii")
        return {"screenshot": "data:image/png;base64," + b64, "viewport": vp}

    async def _click(self, message: dict) -> dict:
        # Coords are CSS px (engine already ran _to_css); Playwright's input
        # model is CSS px -> dispatch as-is, no re-scaling. Do NOT
        # int()-truncate — the wire value is already integer from _to_css's
        # round(), but a fractional coord (future caller) is passed through
        # faithfully (Playwright accepts floats); truncation could cost ~1px.
        x, y = message.get("x", 0), message.get("y", 0)
        await self.page.mouse.click(x, y)
        return {"status": "done", "action_type": "click", "x": x, "y": y}

    async def _type(self, message: dict) -> dict:
        # Numeric pass-through, no int() truncation AND no
        # `or 0` coercion (which would turn a falsey 0.0 into int 0) — use the
        # same get(k, 0) default as _click for strict consistency.
        x = message.get("x", 0)
        y = message.get("y", 0)
        value = message.get("value", "")
        # Playwright keyboard.type() strictly requires a str; the
        # extension's JS path coerces (element.value = 123). Coerce here for
        # transport parity so a numeric model value doesn't fail a headless step.
        if not isinstance(value, str):
            value = str(value)
        # x=y=0 is the focus-only sentinel (REQ-033): type into current focus,
        # no click. Otherwise click to focus, then type.
        if x or y:
            await self.page.mouse.click(x, y)
        key = _SPECIAL_KEYS.get(value.strip().lower())
        if key:
            await self.page.keyboard.press(key)
        else:
            await self.page.keyboard.type(value)
        return {"status": "done", "action_type": "type", "x": x, "y": y, "value": value}

    async def _execute_action(self, message: dict) -> dict:
        # navigate is the ONLY command sent via the generic execute_action
        # envelope (agent_orchestrator._execute_tool) — inspect action.action_type.
        action = message.get("action") or {}
        atype = action.get("action_type")
        if atype == "navigate":
            url = action.get("target", "")
            # REQ-584 SSRF guard: refuse internal/private/metadata targets.
            if is_blocked_navigation(url):
                logger.warning("REQ-584 SSRF guard BLOCKED navigate to %r", url)
                return {"status": "failed", "action_type": "navigate",
                        "error": "navigation target blocked (internal/private/metadata address). " + EXT_HINT}
            # wait_until="domcontentloaded" (NOT "load"). "load" waits
            # for ALL sub-resources (images, 3rd-party trackers), so one slow
            # resource can blow NAVIGATE_TIMEOUT_MS and make goto() THROW — failing
            # the step, which the engine's frame-stability gate cannot rescue (it
            # only handles a captured frame, not a thrown command). DOMContentLoaded
            # fires once the DOM is parsed; the engine's screenshot + frame-stability
            # gate then handle visual readiness — closer to the extension's
            # fire-and-forget chrome.tabs.update navigation.
            await self.page.goto(url, wait_until="domcontentloaded",
                                 timeout=NAVIGATE_TIMEOUT_MS)
            return {"status": "done", "action_type": "navigate", "url": self.page.url}
        return {"status": "failed", "action_type": atype,
                "error": f"unsupported action_type: {atype}"}

    async def _scroll(self, message: dict) -> dict:
        direction = message.get("direction", "down")
        amt_y = max(1, round(self.vh * SCROLL_FRACTION))
        amt_x = max(1, round(self.vw * SCROLL_FRACTION))
        dx = {"left": -amt_x, "right": amt_x}.get(direction, 0)
        dy = {"up": -amt_y, "down": amt_y}.get(direction, 0)
        result = await self.page.evaluate(
            _SCROLL_JS, {"dx": dx, "dy": dy, "threshold": SCROLL_THRESHOLD_PX})
        if not result.get("changed"):
            # Last-resort native wheel over the viewport centre (mirrors the
            # extension's CDP-wheel fallback). REQ-583 constraint #5:
            # report HONESTLY — measure the window scroll before/after and claim
            # changed ONLY if it actually moved. A nested-container move the wheel
            # might cause is not counted (can't confirm it generically); a false
            # NEGATIVE is safe (the model re-reads the next frame), a false
            # POSITIVE ("scrolled" when nothing moved) is the forbidden one.
            try:
                _pos = "() => ({x: Math.round(window.scrollX), y: Math.round(window.scrollY)})"
                before = await self.page.evaluate(_pos)
                await self.page.mouse.move(self.vw / 2, self.vh / 2)
                await self.page.mouse.wheel(dx, dy)
                await self.page.wait_for_timeout(120)
                after = await self.page.evaluate(_pos)
                moved = (abs(after["y"] - before["y"]) > SCROLL_THRESHOLD_PX
                         or abs(after["x"] - before["x"]) > SCROLL_THRESHOLD_PX)
                result = {"changed": bool(moved),
                          "method": "wheel" if moved else "none",
                          "scrollX": after["x"], "scrollY": after["y"]}
            except Exception as exc:  # noqa: BLE001
                logger.warning("REQ-583 headless wheel fallback failed: %r", exc)
        # Brief settle for lazy-loaded content / sticky animations (mirrors the
        # extension's post-scroll 100ms); the engine's frame-stability gate is
        # the authoritative "page is static" signal before the model acts.
        try:
            await self.page.wait_for_timeout(120)
        except Exception:  # noqa: BLE001
            pass
        return result


def build_run_warnings(login_reason, walls) -> list[dict]:
    """REQ-586 No-Silent-Green guardrail: build the loud run-level warning dicts
    from a finished headless run's guardrail state (the driver's ``login_reason``
    + ``walls``). Kept as a pure module function — importable WITHOUT pulling in
    backend.main — so the load-bearing surfacing logic is unit-testable. main.py
    calls this and extends ``run.warnings``; that flows to /runs/{id}, the SSE
    stream, and the durable trace via ExecutionRun.to_dict(). Each entry is
    ``{"type", "text"}``; the login warning fires regardless of run status (a
    login wall poisons aborted/partial runs too)."""
    out: list[dict] = []
    if login_reason:
        out.append({"type": "login_wall", "text": (
            f"Headless landed on what looks like a login wall ({login_reason}) and "
            f"carries none of your session — this run may have tested a login page, "
            f"not your app. {EXT_HINT} (If you intended to test the login page itself, ignore this.)")})
    for wall in dict.fromkeys(walls or []):  # de-dup, preserve first-seen order
        out.append({"type": "headless_wall", "text": (
            f"During this run {wall}, which headless can't drive. {EXT_HINT}")})
    return out


_GUARDRAIL_ERROR_TEXT = (
    "The headless guardrail check could not complete, so this result may not be "
    "trustworthy — re-run, and use the extension if it persists.")


def surface_run_warnings(run, login_reason, walls) -> None:
    """REQ-586: append the loud run-level guardrail
    warnings onto ``run.warnings``, NEVER raising and NEVER silently swallowing a
    wall. Pure + importable without backend.main so the load-bearing surfacing
    (incl. the fallback on its own failure) is unit-testable. Defensive on two
    axes: (a) if ``build_run_warnings`` errors, append a loud fallback warning so
    a wall is never lost into a clean green; (b) if ``run`` was rehydrated
    without a ``warnings`` list (object.__new__ bypassing __init__), initialise
    it rather than crash the finalize path with AttributeError."""
    try:
        notes = build_run_warnings(login_reason, walls)
    except Exception as exc:  # noqa: BLE001 — the safety net must STAY loud
        logger.warning("REQ-586 build_run_warnings failed: %r", exc)
        notes = [{"type": "guardrail_error", "text": _GUARDRAIL_ERROR_TEXT}]
    try:
        if getattr(run, "warnings", None) is None:
            run.warnings = []
        run.warnings.extend(notes)
    except Exception as exc:  # noqa: BLE001 — never block finalize
        logger.warning("REQ-586 run.warnings append failed: %r", exc)
