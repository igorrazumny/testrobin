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
 *   - scroll_viewport — current behavior (REQ-475 cascade lands in PR 2)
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
  window.__testrobin_version = "0.1.0.10";  // bumped per REQ-060; ping/pong returns this for skew detection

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
    const dir = msg.direction || "down";
    const beforeX = window.scrollX, beforeY = window.scrollY;
    const vw = window.innerWidth, vh = window.innerHeight;
    if (dir === "down") window.scrollBy(0, vh);
    else if (dir === "up") window.scrollBy(0, -vh);
    else if (dir === "right") window.scrollBy(vw, 0);
    else if (dir === "left") window.scrollBy(-vw, 0);
    // Wait for scroll to settle
    setTimeout(() => {
      const changed = (window.scrollX !== beforeX || window.scrollY !== beforeY);
      chrome.runtime.sendMessage({
        source: "content", type: "scroll_result",
        step: msg.step || 0,
        data: { changed, scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY) },
      });
    }, 300);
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
  _trMarkerShadow.innerHTML = `
    <style>
      :host { all: initial; }
      .ring {
        position: fixed; width: 30px; height: 30px;
        margin-left: -15px; margin-top: -15px;
        border: 3px dashed #ff3030; border-radius: 50%;
        box-shadow: 0 0 8px 2px rgba(255, 48, 48, 0.7);
        pointer-events: none;
        animation: tr-pulse 1.2s ease-in-out infinite;
      }
      .crosshair { position: fixed; width: 1px; height: 1px; pointer-events: none; }
      .crosshair::before, .crosshair::after {
        content: ""; position: absolute; background: #ff3030;
      }
      .crosshair::before {
        width: 14px; height: 2px; left: -25px; top: -1px;
        box-shadow: 22px 0 0 #ff3030;
      }
      .crosshair::after {
        width: 2px; height: 14px; left: -1px; top: -25px;
        box-shadow: 0 22px 0 #ff3030;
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
        const { x, y } = _trMarkerCurrent;
        _trShowMarker(x, y);
      }
    });
    _trMarkerObserver.observe(document.documentElement, {
      childList: true, subtree: false,
    });
  }
  return host;
}

function _trShowMarker(cssX, cssY) {
  _trEnsureMarkerHost();
  if (!_trMarkerShadow) return;
  const ring = _trMarkerShadow.getElementById("tr-ring");
  const cross = _trMarkerShadow.getElementById("tr-crosshair");
  if (ring) { ring.style.left = cssX + "px"; ring.style.top = cssY + "px"; }
  if (cross) { cross.style.left = cssX + "px"; cross.style.top = cssY + "px"; }
  _trMarkerCurrent = { x: cssX, y: cssY };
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
    try { _trShowMarker(msg.x | 0, msg.y | 0); sendResponse({ ok: true }); }
    catch (err) { sendResponse({ ok: false, error: String(err) }); }
    return true;
  }
  if (msg && msg.type === "hide_marker") {
    try { _trHideMarker(); sendResponse({ ok: true }); }
    catch (err) { sendResponse({ ok: false, error: String(err) }); }
    return true;
  }
});

console.log("[TestRobin] Content script loaded on", window.location.href,
            "version=" + window.__testrobin_version);

}  // end REQ-473 singleton guard
