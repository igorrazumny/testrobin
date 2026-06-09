/**
 * TestRobin Content Script
 *
 * ARCHITECTURAL CONSTRAINT (REQ-037, REQ-476, REQ-529):
 * TestRobin is vision-only. The pipeline takes screenshots IN and emits
 * coordinates OUT. There is NO DOM access of any kind — no targeting,
 * no state read-back, no ground-truth queries. This rule exists because
 * future targets (legacy desktop apps, native Windows/macOS clients)
 * have no DOM at all; any feature that depends on DOM will break the
 * moment we leave the browser. The rule: DOM is not available
 * by default, not in general. Earlier wording said "no DOM-
 * based element-TARGETING"; that loophole let DOM read-back proposals
 * sneak through (REQ-527 v1 was rejected for this exact reason). The
 * strengthened rule covers ANY DOM read or write.
 *
 * ALL action execution (click_at, type_at, select_at, clear_at,
 * navigate) lives in background.js via the Chrome DevTools Protocol.
 *
 * In-scope (post-REQ-476 + REQ-528 cleanup):
 *   - ping/pong liveness (REQ-470)
 *   - Lifecycle ack-only handlers (start_run, finish_run, step_update, step_status)
 *   - take_screenshot — defers to background.js via capture_screenshot relay
 *   - scroll_viewport — REQ-475 3-step cascade (window → container → CDP wheel)
 *   - hitl_confirm — auto-confirm placeholder until dashboard HITL UI exists
 *   - Marker overlay (REQ-052) — show/hide red ring at proposed click coords
 *
 * Browser-only mechanical primitives that touch DOM out of necessity
 * (scroll geometry, marker shadow root, elementsFromPoint scroll-cascade
 * probe) are explicitly carved out as "browser-mechanics" and will need
 * OS-level analogs when we port to non-browser targets — tracked
 * separately, NOT a license to add new DOM features here.
 *
 * scripts/verify_no_dom_actions.sh enforces no resurrection of the
 * deleted DOM-execution path.
 */

// NOTE: Do NOT auto-register as active tab here.
// With content_scripts matching <all_urls>, this script loads on EVERY page
// (Gmail, Google, etc.) and would hijack activeTabId from the test target.
// activeTabId is set explicitly by: popup.js (Connect) and openAndActivateTab (navigate).

// REQ-473: singleton guard. background.js may re-execute this script
// defensively on SPA transitions (REQ-432) — MV3 executeScript re-runs the
// file in the same isolated world, stacking top-level onMessage listeners
// otherwise. Wrap the entire body in `if (!loaded) { ... }` so a second
// injection short-circuits.
//
// If the listener crashes (and __testrobin_loaded stays true), background.js
// must `executeScript({func: () => delete window.__testrobin_loaded})` BEFORE
// re-injection — see _injectContentScripts() flag-clear path.
//
// The IIFE / top-level-return approach does not work: a standard
// `if` block is the required pattern.
if (!window.__testrobin_loaded) {
  window.__testrobin_loaded = true;
  window.__testrobin_version = "0.1.0.45";  // ping/pong returns this for skew detection

// Listen for commands from background (routed from backend)
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "ping") {
    // REQ-470: liveness probe returns the running version for skew detection
    sendResponse({ type: "pong", url: window.location.href, version: window.__testrobin_version });
    return;
  }

  if (msg.type === "start_run") {
    sendResponse({ source: "content", type: "run_started" });
    return;
  }

  if (msg.type === "finish_run") {
    sendResponse({ source: "content", type: "run_finished" });
    return;
  }

  if (msg.type === "step_update") {
    sendResponse({ source: "content", type: "update_ack" });
    return;
  }

  if (msg.type === "step_status") {
    sendResponse({ source: "content", type: "status_ack" });
    return;
  }

  // --- Vision-based coordinate actions (V2) ---

  if (msg.type === "take_screenshot") {
    // REQ-557: GUARANTEED CLEAR. By default, unconditionally remove any live click marker BEFORE
    // capturing, and wait for a repaint (double requestAnimationFrame) so the removal is in the
    // captured frame. This makes the live marker safe to re-enable: a model-facing screenshot can
    // NEVER contain a marker regardless of whether a hide_marker was sent or raced — closing the
    // REQ-544 persisting-reticle failure mode at the capture, not via a matched hide.
    //
    // EXCEPTION (REQ-557): a capture that sets `keep_marker: true` is left untouched. The
    // REQ-052 confirm loop DELIBERATELY screenshots its own marker for the model to confirm, so
    // clearing it there would break that path (REQ-557 criterion 4 — no confirm-path regression).
    const _keep = (msg.keep_marker === true);
    if (!_keep) _trRemoveMarkerHard();
    const _doCapture = () => {
      requestScreenshot().then((screenshot) => {
        const viewport = {
          width: window.innerWidth,
          height: window.innerHeight,
          scrollX: Math.round(window.scrollX),
          scrollY: Math.round(window.scrollY),
          pageWidth: document.documentElement.scrollWidth,
          pageHeight: document.documentElement.scrollHeight,
          devicePixelRatio: window.devicePixelRatio || 1,
        };
        chrome.runtime.sendMessage({
          source: "content", type: "screenshot_result",
          step: msg.step || 0, data: { screenshot, viewport },
        });
      });
    };
    // Double-rAF only when we cleared (so the removal is painted before capture); keep-marker
    // captures snapshot immediately. REQ-557: rAF is PAUSED in a backgrounded tab, so guard
    // the cleared path with a setTimeout fallback (fires _doCapture exactly once) — the capture
    // must never hang waiting for a paint that won't come.
    if (_keep) {
      _doCapture();
    } else {
      let _fired = false;
      const _go = () => { if (!_fired) { _fired = true; _doCapture(); } };
      requestAnimationFrame(() => requestAnimationFrame(_go));
      setTimeout(_go, 250);
    }
    sendResponse({ source: "content", type: "screenshot_ack" });
    return true;
  }

  if (msg.type === "scroll_viewport") {
    // REQ-475 3-step cascade: window → topmost nested container → CDP wheel.
    // Demo-critical fix for Google-Forms-style nested-overflow
    // pages where window.scrollBy is a no-op.  4px threshold defeats sticky-
    // header false-positives where the window scrolls 1-2px from header-
    // shrink animation while real content stays put.
    _trScrollCascade(msg).catch((err) => {
      console.error("[TestRobin] REQ-475 scroll cascade threw:", err);
      chrome.runtime.sendMessage({
        source: "content", type: "scroll_result",
        step: msg.step || 0,
        data: {
          changed: false, method: "none", error: String(err),
          scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
        },
      });
    });
    sendResponse({ source: "content", type: "scroll_ack" });
    return true;
  }

  if (msg.type === "hitl_confirm") {
    // INTENTIONAL: Auto-confirm until dashboard HITL UI is implemented.
    // Without this, the orchestrator hangs indefinitely waiting for a
    // response that can never arrive (overlay was the only UI, now removed).
    // Uses chrome.runtime.sendMessage (not sendResponse) because the
    // orchestrator receives decisions via background onMessage → WebSocket.
    console.warn("[TestRobin] HITL auto-confirmed (no overlay UI) — step", msg.step);
    chrome.runtime.sendMessage({
      source: "content",
      type: "hitl_response",
      step: msg.step,
      decision: "confirm",
      auto: true,  // Marks this as auto-confirmed, not human-verified
    });
    sendResponse({ source: "content", type: "hitl_ack" });
    return;
  }
});

// --- Screenshot relay ---

function requestScreenshot() {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type: "capture_screenshot" }, (resp) => {
      resolve(resp?.screenshot || null);
    });
  });
}

// ============================================================
// REQ-475: Scroll cascade — window → nested container → CDP wheel
// ============================================================
//
// `window.scrollBy(0, vh)` is a no-op on modern SPAs with fixed-body +
// internal overflow:auto layouts (Google Forms, Salesforce,
// Linear, Notion).  The original `scroll_viewport` returned changed=false
// silently in that case, but the agent saw a stable post-scroll screenshot
// and decided "we're at the bottom" — masking the true root cause of
// 3-of-3 demo step-3 failures (PDF 2357b013).
//
// Cascade:
//   Step 1  window.scrollBy() — succeeds when changed > 4 px
//   Step 2  topmost nested scrollable container at probe point — same threshold
//   Step 3  CDP-driven mouseWheel at the probe point (fired by background.js)
//             — focus-independent, defeats textarea/contenteditable focus traps
//
// The > 4 px threshold is the subpixel guard (sticky headers
// that shrink on scroll cause 1-2 px window scrollY drift that doesn't
// represent real progress).

const TR_SCROLL_THRESHOLD_PX = 4;
const TR_SCROLL_SETTLE_POLL_MS = 50;
// REQ-568: scrolls now animate SMOOTHLY (behavior:"smooth") so a watching user can
// follow the page move instead of a jarring jump. A smooth scroll keeps changing
// position for its whole animation, so the settle poll exits via the TWO-STABLE-CHECKS
// path the moment the animation LANDS (position stops changing) — NOT early; the early
// exit only happens for an instant / no-op scroll. The ceiling below is just a safety cap
// for a page that never stabilizes; it is set well above a normal smooth-scroll duration
// (Chrome's is ~time-based, a few hundred ms, not proportional to device speed). Even if
// this ceiling ever fired mid-animation on a very slow page, the REQ-570 backend
// frame-stability gate (the orchestrator captures until two consecutive frames are
// pixel-identical before the model acts) is the authoritative backstop, so a mid-animation
// frame is not what the model acts on.
const TR_SCROLL_SETTLE_MAX_MS = 2000;
// REQ-568: how long to wait for a SMOOTH (async) scroll to START moving before treating it
// as a no-op (already at the end). Generous so a slow page's animation-start latency isn't
// mistaken for "no scroll".
const TR_SCROLL_START_MAX_MS = 600;
// REQ-568: viewport fraction per scroll for the smooth animation (matches _trDeltaFor).
const TR_SCROLL_BEHAVIOR = "smooth";

function _trAxisFor(direction) {
  return (direction === "left" || direction === "right") ? "horizontal" : "vertical";
}

// REQ-568: scroll by a FRACTION of the viewport (overlap), not a full screen.
// A full-viewport step (the pre-REQ-568 behavior) dumped a just-revealed control
// at the VERY TOP edge of the new view; combined with GPT-5.4's constant ~32px-low
// grounding bias that made small targets (stars/radios) unclickable right after a
// scroll (proven from run 417db7eb REQ-567 traces). ~25% overlap keeps the revealed
// control comfortably inside the viewport, off the top edge, where the bias is
// recoverable. This is the 0.8× overlap REQ-524 tried; REQ-525 reverted it only for
// the unrelated `usedSnap` fake-success loop (since deleted). The cascade's >4px
// change check works fine for a partial delta, and REQ-567 gives the observability
// the old _trDeltaFor comment said overlap needed before retrying.
const TR_SCROLL_FRACTION = 0.75;

function _trDeltaFor(direction) {
  const vw = window.innerWidth, vh = window.innerHeight;
  const stepY = Math.max(1, Math.round(vh * TR_SCROLL_FRACTION));
  const stepX = Math.max(1, Math.round(vw * TR_SCROLL_FRACTION));
  if (direction === "down") return { dx: 0, dy: stepY };
  if (direction === "up") return { dx: 0, dy: -stepY };
  if (direction === "right") return { dx: stepX, dy: 0 };
  if (direction === "left") return { dx: -stepX, dy: 0 };
  return { dx: 0, dy: stepY };  // default "down"
}

// Per-axis + per-direction scroll capacity check (// separate axis from direction so the capacity branch fires on the
// correct dimension; the original draft confused them).
function _trIsScrollable(el, direction) {
  if (!el || el === document.documentElement || el === document.body) return false;
  if (el.nodeType !== Node.ELEMENT_NODE) return false;
  const cs = getComputedStyle(el);
  const axis = _trAxisFor(direction);
  const overflow = (axis === "vertical") ? cs.overflowY : cs.overflowX;
  if (overflow !== "auto" && overflow !== "scroll" && overflow !== "overlay") return false;
  if (axis === "vertical") {
    if (el.scrollHeight - el.clientHeight <= TR_SCROLL_THRESHOLD_PX) return false;
    if (direction === "down") return el.scrollTop + el.clientHeight + TR_SCROLL_THRESHOLD_PX < el.scrollHeight;
    if (direction === "up") return el.scrollTop > TR_SCROLL_THRESHOLD_PX;
  } else {
    if (el.scrollWidth - el.clientWidth <= TR_SCROLL_THRESHOLD_PX) return false;
    if (direction === "right") return el.scrollLeft + el.clientWidth + TR_SCROLL_THRESHOLD_PX < el.scrollWidth;
    if (direction === "left") return el.scrollLeft > TR_SCROLL_THRESHOLD_PX;
  }
  return false;
}

// 5-point probe (center-only misses sidebars, drawers,
// off-center split panes).  Returns the first topmost scrollable element
// across center, top-center, bottom-center, center-left, center-right.
function _trFindScrollContainer(direction) {
  const vw = window.innerWidth, vh = window.innerHeight;
  const cx = Math.floor(vw / 2), cy = Math.floor(vh / 2);
  const probes = [
    { x: cx, y: cy, label: "center" },
    { x: cx, y: Math.floor(vh * 0.25), label: "top" },
    { x: cx, y: Math.floor(vh * 0.75), label: "bottom" },
    { x: Math.floor(vw * 0.25), y: cy, label: "left" },
    { x: Math.floor(vw * 0.75), y: cy, label: "right" },
  ];
  for (const p of probes) {
    const stack = document.elementsFromPoint(p.x, p.y) || [];
    for (const el of stack) {
      if (_trIsScrollable(el, direction)) {
        return { el, probe: p };
      }
    }
  }
  return null;
}

// Two-phase settle (REQ-568). With behavior:"smooth" the scroll is ASYNC — it starts a
// frame or two AFTER scrollBy() returns. A naive "two stable checks" can therefore fire
// BEFORE the animation moves (position still == start) and return prematurely, which makes
// the window-scroll branch see windowChanged=false and fall through to ALSO scroll a
// container → double-scroll (a race). So:
//   Phase 1 — wait for movement to BEGIN (cap TR_SCROLL_START_MAX_MS). If it never moves,
//             it's a genuine no-op (already at the end) → return; the caller's >4px delta
//             check then correctly reports changed=false.
//   Phase 2 — wait for the animation to LAND (two consecutive <=1px checks), cap
//             TR_SCROLL_SETTLE_MAX_MS.
// The backend REQ-570 frame-stability gate is the authoritative "page is static" signal
// before the model acts; this just makes the extension's own success/route detection honest.
async function _trWaitForScrollSettle(getPos) {
  const p0 = getPos();
  // Phase 1: wait for the smooth animation to actually start moving.
  let moved = false;
  const startDeadline = Date.now() + TR_SCROLL_START_MAX_MS;
  while (Date.now() < startDeadline) {
    await new Promise(r => setTimeout(r, TR_SCROLL_SETTLE_POLL_MS));
    const c = getPos();
    if (Math.abs(c.x - p0.x) > 1 || Math.abs(c.y - p0.y) > 1) { moved = true; break; }
  }
  if (!moved) return;  // no-op scroll — let the delta check decide
  // Phase 2: wait for it to stop.
  let prev = getPos();
  let stable = 0;
  const settleDeadline = Date.now() + TR_SCROLL_SETTLE_MAX_MS;
  while (Date.now() < settleDeadline) {
    await new Promise(r => setTimeout(r, TR_SCROLL_SETTLE_POLL_MS));
    const cur = getPos();
    if (Math.abs(cur.x - prev.x) <= 1 && Math.abs(cur.y - prev.y) <= 1) {
      stable += 1;
      if (stable >= 2) return;
    } else {
      stable = 0;
      prev = cur;
    }
  }
}

async function _trScrollCascade(msg) {
  const direction = msg.direction || "down";
  const step = msg.step || 0;
  const axis = _trAxisFor(direction);
  const { dx, dy } = _trDeltaFor(direction);

  // --- Step 1: window scroll ---
  // REQ-525 revert: REQ-524's snap-to-end + usedSnap short-circuit
  // collapsed container-scrolled pages (Google Forms) into a fake-
  // success loop. Window scroll now reuses the pre-REQ-524 logic:
  // try scrollBy, succeed only if delta > TR_SCROLL_THRESHOLD_PX (4px),
  // otherwise fall through to container step. Cleaner failure mode:
  // the cascade actually visits step 2 when window isn't the scroller.
  const windowBeforeX = window.scrollX, windowBeforeY = window.scrollY;
  window.scrollBy({ left: dx, top: dy, behavior: TR_SCROLL_BEHAVIOR });  // REQ-568: smooth
  await _trWaitForScrollSettle(() => ({ x: window.scrollX, y: window.scrollY }));
  const windowChanged = (axis === "vertical")
    ? Math.abs(window.scrollY - windowBeforeY) > TR_SCROLL_THRESHOLD_PX
    : Math.abs(window.scrollX - windowBeforeX) > TR_SCROLL_THRESHOLD_PX;
  if (windowChanged) {
    // REQ-538: stabilization delay after successful scroll. Pages with lazy-
    // loaded images, sticky-header animations, or scroll-driven CSS transitions
    // need a brief settle window before the next screenshot. Without this,
    // the AI captures a mid-animation state and clicks at a coord whose target
    // has since moved (the "State Drift" hypothesis).
    await new Promise(r => setTimeout(r, 100));
    chrome.runtime.sendMessage({
      source: "content", type: "scroll_result", step,
      data: {
        changed: true, method: "window",
        scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
        deltaX: window.scrollX - windowBeforeX, deltaY: window.scrollY - windowBeforeY,
      },
    });
    return;
  }

  // --- Step 2: topmost nested container ---
  const found = _trFindScrollContainer(direction);
  if (found) {
    const { el, probe } = found;
    const beforeTop = el.scrollTop, beforeLeft = el.scrollLeft;
    el.scrollBy({ left: dx, top: dy, behavior: TR_SCROLL_BEHAVIOR });  // REQ-568: smooth
    await _trWaitForScrollSettle(() => ({ x: el.scrollLeft, y: el.scrollTop }));
    const containerChanged = (axis === "vertical")
      ? Math.abs(el.scrollTop - beforeTop) > TR_SCROLL_THRESHOLD_PX
      : Math.abs(el.scrollLeft - beforeLeft) > TR_SCROLL_THRESHOLD_PX;
    if (containerChanged) {
      // REQ-538: stabilization delay (see window-scroll branch above).
      await new Promise(r => setTimeout(r, 100));
      chrome.runtime.sendMessage({
        source: "content", type: "scroll_result", step,
        data: {
          changed: true, method: "container",
          containerTag: el.tagName, containerProbe: probe.label,
          scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
          deltaX: el.scrollLeft - beforeLeft, deltaY: el.scrollTop - beforeTop,
        },
      });
      return;
    }
    // Step 2 attempted but no change — fall through to Step 3 with the same
    // probe point so the CDP wheel fires over the element we just tried.
    chrome.runtime.sendMessage({
      source: "content", type: "scroll_needs_wheel", step, direction,
      data: {
        probeX: probe.x, probeY: probe.y,
        devicePixelRatio: window.devicePixelRatio || 1,
        scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
      },
    });
    return;
  }

  // No container found either — Step 3 with viewport-center probe.
  chrome.runtime.sendMessage({
    source: "content", type: "scroll_needs_wheel", step, direction,
    data: {
      probeX: Math.floor(window.innerWidth / 2),
      probeY: Math.floor(window.innerHeight / 2),
      devicePixelRatio: window.devicePixelRatio || 1,
      scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
    },
  });
}

// ============================================================
// REQ-052: Pre-click target marker (Shadow-DOM with MutationObserver)
// ============================================================
//
// Renders a small dashed ring at the AI's proposed click coordinates,
// visible BEFORE the click is dispatched. The agent gets a second-pass
// screenshot of this marker and confirms before commit.
//
// Constraints:
//   * pointer-events: none — never intercepts a real click
//   * Shadow DOM root attached to document.documentElement so it
//     survives React/Vue/SPA re-renders that would wipe body-level
//     injections.
//   * MutationObserver re-attaches the host if a page script removes it.
//   * Pure visualization, no input simulation — compatible with the
//     no-DOM-actions rule (REQ-037 sensor precedent).
//
const TR_MARKER_HOST_ID = "__testrobin_target_marker_host__";
let _trMarkerHost = null;
let _trMarkerShadow = null;
let _trMarkerObserver = null;
let _trMarkerCurrent = null;  // {x, y} in CSS px; null when hidden

// REQ-467: marker generation counter (simple integer,
// not UUID). Each show_marker bumps the counter; hide_marker is rejected
// if msg.generationId doesn't match the current generation. Defeats the
// race where a delayed hide_marker from generation N tears down a marker
// that was just shown for generation N+1 (re-using the same host element
// makes the bug invisible without explicit generation tracking).
let _trMarkerGenerationId = 0;

function _trEnsureMarkerHost() {
  if (_trMarkerHost && _trMarkerHost.isConnected) return _trMarkerHost;

  const host = document.createElement("div");
  host.id = TR_MARKER_HOST_ID;
  host.style.cssText = "all: initial; position: fixed; top: 0; left: 0; "
    + "width: 0; height: 0; pointer-events: none; z-index: 2147483647;";
  const root = (document.documentElement || document.body);
  root.appendChild(host);
  _trMarkerHost = host;
  _trMarkerShadow = host.attachShadow({ mode: "closed" });
  // REQ-518 — marker COLOR rotation per confirmation round.
  // The original single-color marker (red ring + crosshair) collides
  // perceptually with red Clear Form text / red destructive controls,
  // hurting AI localization in those exact cases. Cycle through 5
  // colors indexed by round_idx % 5 so at least one round shows a
  // marker with high contrast against the underlying background.
  // REQ-538 (2026-05-31): shape is now CONSTANT across all variants
  // (solid ring + crosshair, transparent center). The earlier shape
  // rotation introduced AI-confirmation noise — the model had to
  // normalize 5 different visual presentations to answer the "is the
  // marker on the target?" question. Only color rotates now.
  //
  // The five variants live in CSS-variable + class-toggle form so each
  // _trShowMarker(roundIdx) call swaps them without re-templating the
  // shadow root.  Variant 0 == the original red dashed ring + crosshair
  // (preserves existing visual familiarity on the AI's first look).
  _trMarkerShadow.innerHTML = `
    <style>
      :host { all: initial; --tr-color: #ff3030; --tr-color-soft: rgba(255, 48, 48, 0.7); }
      :host(.v0) { --tr-color: #ff3030; --tr-color-soft: rgba(255, 48, 48, 0.7); }
      :host(.v1) { --tr-color: #1e6bff; --tr-color-soft: rgba(30, 107, 255, 0.7); }
      :host(.v2) { --tr-color: #cc1ecc; --tr-color-soft: rgba(204, 30, 204, 0.7); }
      :host(.v3) { --tr-color: #1ea54e; --tr-color-soft: rgba(30, 165, 78, 0.7); }
      :host(.v4) { --tr-color: #ff8a00; --tr-color-soft: rgba(255, 138, 0, 0.7); }
      /* REQ-538: shape is now CONSTANT across all variants (solid ring +
         crosshair, transparent center). Only COLOR rotates per round to
         provide background contrast (REQ-518's actual functional goal).
         Prior shape rotation introduced AI-confirmation noise per the
         REQ-538 — the model had to mentally normalize 5
         different visual presentations to answer 'is the marker on the
         target?'. Now the shape is identical every round; only hue varies. */
      .ring {
        position: fixed; width: 30px; height: 30px;
        margin-left: -15px; margin-top: -15px;
        border: 2px solid var(--tr-color); border-radius: 50%;
        box-shadow: 0 0 6px 1px var(--tr-color-soft);
        pointer-events: none;
        animation: tr-pulse 1.2s ease-in-out infinite;
      }
      .crosshair { position: fixed; width: 1px; height: 1px; pointer-events: none; }
      .crosshair::before, .crosshair::after {
        content: ""; position: absolute; background: var(--tr-color);
      }
      .crosshair::before {
        width: 14px; height: 1px; left: -25px; top: -0.5px;
        box-shadow: 22px 0 0 var(--tr-color);
      }
      .crosshair::after {
        width: 1px; height: 14px; left: -0.5px; top: -25px;
        box-shadow: 0 22px 0 var(--tr-color);
      }
      @keyframes tr-pulse {
        0%, 100% { transform: scale(1); opacity: 1; }
        50% { transform: scale(1.15); opacity: 0.7; }
      }
    </style>
    <div class="ring" id="tr-ring"></div>
    <div class="crosshair" id="tr-crosshair"></div>
  `;

  // MutationObserver: re-inject if the SPA wipes our host.
  if (!_trMarkerObserver) {
    _trMarkerObserver = new MutationObserver(() => {
      if (_trMarkerCurrent && (!_trMarkerHost || !_trMarkerHost.isConnected)) {
        _trMarkerHost = null;
        _trMarkerShadow = null;
        const { x, y, roundIdx } = _trMarkerCurrent;
        _trShowMarker(x, y, roundIdx);
      }
    });
    _trMarkerObserver.observe(document.documentElement, {
      childList: true, subtree: false,
    });
  }
  return host;
}

function _trShowMarker(cssX, cssY, roundIdx) {
  _trEnsureMarkerHost();
  if (!_trMarkerShadow) return;
  // REQ-518 — pick a variant class for this round. Defaults to v0
  // (red dashed ring + crosshair) when roundIdx is absent so legacy
  // callers and the MutationObserver re-show keep the original look.
  const idx = Number.isFinite(roundIdx) ? Math.max(0, Math.floor(roundIdx)) : 0;
  const variant = "v" + (idx % 5);
  if (_trMarkerHost) {
    _trMarkerHost.classList.remove("v0", "v1", "v2", "v3", "v4");
    _trMarkerHost.classList.add(variant);
  }
  const ring = _trMarkerShadow.getElementById("tr-ring");
  const cross = _trMarkerShadow.getElementById("tr-crosshair");
  if (ring) { ring.style.left = cssX + "px"; ring.style.top = cssY + "px"; }
  if (cross) { cross.style.left = cssX + "px"; cross.style.top = cssY + "px"; }
  _trMarkerCurrent = { x: cssX, y: cssY, roundIdx: idx };
}

function _trHideMarker() {
  _trMarkerCurrent = null;
  if (_trMarkerHost && _trMarkerHost.isConnected) {
    _trMarkerHost.remove();
  }
  _trMarkerHost = null;
  _trMarkerShadow = null;
}

// REQ-557: UNCONDITIONAL marker clear, used before every capture. Unlike _trHideMarker (which
// relies on the tracked _trMarkerHost ref and a generationId-matched hide), this removes the
// marker host BY ID — catching any stray/duplicate host even if the ref went stale — and nulls
// _trMarkerCurrent FIRST so the MutationObserver does not re-inject the marker after removal. This
// is the guarantee that the model's screenshots are marker-free regardless of hide races.
function _trRemoveMarkerHard() {
  _trMarkerCurrent = null;
  let host = document.getElementById(TR_MARKER_HOST_ID);
  while (host) {                       // remove any duplicates defensively
    host.remove();
    host = document.getElementById(TR_MARKER_HOST_ID);
  }
  _trMarkerHost = null;
  _trMarkerShadow = null;
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg && msg.type === "show_marker") {
    try {
      _trMarkerGenerationId += 1;
      // REQ-518: pass roundIdx through to the variant picker.  Defaults to 0
      // when the orchestrator omits it (back-compat with pre-REQ-518 calls).
      // Normalize ONCE here so the visual variant AND the
      // telemetry payload always agree. Previously the visual class used
      // `typeof === "number"` guard but the payload re-computed via
      // `Math.floor(msg.roundIdx) % 5` without the same guard, producing
      // `vNaN` in logs whenever roundIdx was a string or missing.
      const rawIdx = (typeof msg.roundIdx === "number" && Number.isFinite(msg.roundIdx))
        ? msg.roundIdx : 0;
      const normalizedIdx = Math.max(0, Math.floor(rawIdx)) % 5;
      _trShowMarker(msg.x | 0, msg.y | 0, normalizedIdx);
      // REQ-467: hand the generationId back so background.js can pass it
      // to the matching hide_marker call.
      sendResponse({ ok: true, generationId: _trMarkerGenerationId, variant: "v" + normalizedIdx });
    } catch (err) {
      sendResponse({ ok: false, error: String(err) });
    }
    return true;
  }
  if (msg && msg.type === "hide_marker") {
    try {
      // REQ-467: reject hide_marker requests carrying a stale generationId.
      // A delayed hide for an earlier show — common when a previous step's
      // confirmation loop straggles into the next step — must not tear
      // down the marker that the new step just rendered.
      const requested = (msg.generationId === undefined) ? null : Number(msg.generationId);
      if (requested !== null && requested !== _trMarkerGenerationId) {
        sendResponse({
          ok: true, ignored: true, reason: "stale_generation",
          requested, current: _trMarkerGenerationId,
        });
        return true;
      }
      _trHideMarker();
      sendResponse({ ok: true, generationId: _trMarkerGenerationId });
    } catch (err) {
      sendResponse({ ok: false, error: String(err) });
    }
    return true;
  }
});

console.log("[TestRobin] Content script loaded on", window.location.href,
            "version=" + window.__testrobin_version);

}  // end REQ-473 singleton guard
