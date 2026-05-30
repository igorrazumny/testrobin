/**
 * TestRobin Content Script
 *
 * ARCHITECTURAL CONSTRAINT (REQ-037, REQ-476):
 * TestRobin is vision-first. ALL action execution (click_at, type_at,
 * select_at, clear_at, navigate) lives in background.js via the Chrome
 * DevTools Protocol. content.js MUST NOT contain DOM-based element-
 * targeting code paths. Do not add such paths here without an
 * architectural REQ.
 *
 * In-scope (post-REQ-476 cleanup 2026-05-28):
 *   - ping/pong liveness (REQ-470)
 *   - Lifecycle ack-only handlers (start_run, finish_run, step_update, step_status)
 *   - take_screenshot — defers to background.js via capture_screenshot relay
 *   - scroll_viewport — REQ-475 3-step cascade (window → container → CDP wheel)
 *   - hitl_confirm — auto-confirm placeholder until dashboard HITL UI exists
 *   - Marker overlay (REQ-052) — show/hide red ring at proposed click coords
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
  window.__testrobin_version = "0.1.0.18";  // bumped per REQ-060; ping/pong returns this for skew detection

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
const TR_SCROLL_SETTLE_MAX_MS = 300;

function _trAxisFor(direction) {
  return (direction === "left" || direction === "right") ? "horizontal" : "vertical";
}

function _trDeltaFor(direction) {
  // REQ-524 B (80% overshoot): consecutive scrolls overlap by ~20% so a
  // target near the previous viewport's boundary lands inside the next
  // viewport with margin, never on its edge. Pre-REQ-524 this was a
  // full viewport per scroll, causing the Clear-form-at-edge failure
  // observed on the 2026-05-30 Google Forms run.
  const vw = window.innerWidth, vh = window.innerHeight;
  const stepX = Math.round(vw * 0.8);
  const stepY = Math.round(vh * 0.8);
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

// Polling settle (replace blind 300ms sleep with
// 50ms poll, max 300ms, stop on two stable consecutive checks).  Returns
// when the scroll position has stopped changing OR max is reached.
async function _trWaitForScrollSettle(getPos) {
  let prev = getPos();
  let stable = 0;
  const start = Date.now();
  while (Date.now() - start < TR_SCROLL_SETTLE_MAX_MS) {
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
  const vw = window.innerWidth, vh = window.innerHeight;
  // REQ-524: legacy/quirks-mode pages where
  // document.body is taller than document.documentElement would have
  // their full page height under-reported using documentElement alone.
  // That would cause premature snap-to-end and false at_bottom telemetry
  // on those pages. Math.max across both elements covers the quirk.
  const pageWidth = Math.max(
    document.documentElement.scrollWidth,
    document.body ? document.body.scrollWidth : 0,
  );
  const pageHeight = Math.max(
    document.documentElement.scrollHeight,
    document.body ? document.body.scrollHeight : 0,
  );

  // --- Step 1: window scroll ---
  // REQ-524 C (snap-to-end if close): if a normal scrollBy would leave
  // less than 30% of a viewport between the new position and the
  // page boundary, jump directly to the boundary instead. This
  // eliminates the "scroll once, end up with target dangling at the
  // edge, can't reliably click" failure mode. Reports method:
  // "window-snap" so the AI sees the difference in the result string.
  const windowBeforeX = window.scrollX, windowBeforeY = window.scrollY;
  let usedSnap = false;
  if (axis === "vertical") {
    const remainingDown = pageHeight - (windowBeforeY + vh);
    const remainingUp = windowBeforeY;
    if (direction === "down" && remainingDown > 0 && remainingDown < vh * 0.3) {
      window.scrollTo(windowBeforeX, pageHeight);
      usedSnap = true;
    } else if (direction === "up" && remainingUp > 0 && remainingUp < vh * 0.3) {
      window.scrollTo(windowBeforeX, 0);
      usedSnap = true;
    } else {
      window.scrollBy(dx, dy);
    }
  } else {
    const remainingRight = pageWidth - (windowBeforeX + vw);
    const remainingLeft = windowBeforeX;
    if (direction === "right" && remainingRight > 0 && remainingRight < vw * 0.3) {
      window.scrollTo(pageWidth, windowBeforeY);
      usedSnap = true;
    } else if (direction === "left" && remainingLeft > 0 && remainingLeft < vw * 0.3) {
      window.scrollTo(0, windowBeforeY);
      usedSnap = true;
    } else {
      window.scrollBy(dx, dy);
    }
  }
  await _trWaitForScrollSettle(() => ({ x: window.scrollX, y: window.scrollY }));
  // REQ-524 needs-human fix: if snap-to-end fired, we
  // intentionally jumped the AI to the page boundary. The resulting
  // delta could be < 4px (TR_SCROLL_THRESHOLD_PX) if the AI was
  // already 1-4 pixels from the bottom — without the `usedSnap`
  // short-circuit, the cascade would mark the scroll as unchanged
  // and fall through to scroll a container instead, which would
  // surprise the AI mid-decision. Snap intent is explicit, so
  // report it as a successful scroll regardless of the pixel delta.
  const windowChanged = usedSnap || (
    (axis === "vertical")
      ? Math.abs(window.scrollY - windowBeforeY) > TR_SCROLL_THRESHOLD_PX
      : Math.abs(window.scrollX - windowBeforeX) > TR_SCROLL_THRESHOLD_PX
  );
  if (windowChanged) {
    chrome.runtime.sendMessage({
      source: "content", type: "scroll_result", step,
      data: {
        changed: true, method: usedSnap ? "window-snap" : "window",
        scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY),
        deltaX: window.scrollX - windowBeforeX, deltaY: window.scrollY - windowBeforeY,
        // REQ-524 A: page + viewport dimensions in the payload so the
        // orchestrator can compute scroll position % using the correct
        // denominator (pageHeight - viewportHeight).
        // The earlier payload only included pageHeight/pageWidth, forcing
        // the backend to fall back to pageHeight-1 as a denominator, which
        // structurally never reports at_bottom on real pages (where scrollY
        // maxes out at pageHeight - innerHeight).
        pageWidth, pageHeight, viewportWidth: vw, viewportHeight: vh,
      },
    });
    return;
  }

  // --- Step 2: topmost nested container ---
  const found = _trFindScrollContainer(direction);
  if (found) {
    const { el, probe } = found;
    const beforeTop = el.scrollTop, beforeLeft = el.scrollLeft;
    el.scrollBy({ left: dx, top: dy, behavior: "auto" });
    await _trWaitForScrollSettle(() => ({ x: el.scrollLeft, y: el.scrollTop }));
    const containerChanged = (axis === "vertical")
      ? Math.abs(el.scrollTop - beforeTop) > TR_SCROLL_THRESHOLD_PX
      : Math.abs(el.scrollLeft - beforeLeft) > TR_SCROLL_THRESHOLD_PX;
    if (containerChanged) {
      // REQ-524 A: container scrolls do NOT change
      // window.scrollY, so sending document-level pageHeight + the
      // unchanged window scrollY would make the backend report
      // pos=0%/at_top repeatedly while the container actually scrolls
      // to its bottom. Omit pageWidth/pageHeight/viewport* from this
      // payload — the backend's _scroll_position_suffix gracefully
      // degrades to no suffix when those keys are absent. Properly
      // computing container-scroll percentages (using el.scrollHeight /
      // el.clientHeight / el.scrollTop) is intentionally out of REQ-524
      // scope; deltaY still surfaces forward progress.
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
  // REQ-518 — marker color + style ROTATION per confirmation round.
  // The original single-style marker (red dashed ring + red crosshair)
  // collides perceptually with red Clear Form text / red destructive
  // controls, hurting AI localization in those exact cases.  Cycle
  // through 5 variants indexed by round_idx % 5 so each consecutive
  // round shows a visually distinct marker — at least one rendering
  // will have high enough contrast against any underlying background.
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
      .ring {
        position: fixed; width: 30px; height: 30px;
        margin-left: -15px; margin-top: -15px;
        border: 3px dashed var(--tr-color); border-radius: 50%;
        box-shadow: 0 0 8px 2px var(--tr-color-soft);
        pointer-events: none;
        animation: tr-pulse 1.2s ease-in-out infinite;
      }
      /* Per-variant ring styling. Two concentric rings for v2 use a second
         layer rendered as box-shadow ring offset from the border, so the
         shadow DOM stays single-element. */
      :host(.v1) .ring { border-style: solid; }
      :host(.v2) .ring { border-style: solid; box-shadow: 0 0 0 4px var(--tr-color), 0 0 8px 6px var(--tr-color-soft); }
      :host(.v3) .ring { display: none; }
      :host(.v4) .ring { border-style: dashed; }
      .crosshair { position: fixed; width: 1px; height: 1px; pointer-events: none; }
      .crosshair::before, .crosshair::after {
        content: ""; position: absolute; background: var(--tr-color);
      }
      .crosshair::before {
        width: 14px; height: 2px; left: -25px; top: -1px;
        box-shadow: 22px 0 0 var(--tr-color);
      }
      .crosshair::after {
        width: 2px; height: 14px; left: -1px; top: -25px;
        box-shadow: 0 22px 0 var(--tr-color);
      }
      /* v4 drops the crosshair so the ring alone is the cue; v3 is
         crosshair-only (ring already display:none). */
      :host(.v4) .crosshair { display: none; }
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
