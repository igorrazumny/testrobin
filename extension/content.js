/**
 * TestRobin Content Script
 *
 * Injected into the target page (e.g., Emerson PKM).
 * Reads DOM, executes actions, captures state.
 */

// NOTE: Do NOT auto-register as active tab here.
// With content_scripts matching <all_urls>, this script loads on EVERY page
// (Gmail, Google, etc.) and would hijack activeTabId from the test target.
// activeTabId is set explicitly by: popup.js (Connect) and openAndActivateTab (navigate).

// Listen for commands from background (routed from backend)
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "ping") {
    sendResponse({ type: "pong", url: window.location.href });
    return;
  }

  if (msg.type === "read_dom") {
    const state = readPageState();
    sendResponse({ source: "content", type: "dom_state", data: state });
    return;
  }

  if (msg.type === "execute_action") {
    const stepNum = msg.step || 0;
    // Capture before screenshot, execute, capture after screenshot
    captureAndExecute(msg.action, stepNum).then((result) => {
      chrome.runtime.sendMessage(
        { source: "content", type: "action_result", step: stepNum, data: result }
      );
    });
    sendResponse({ source: "content", type: "action_ack" });
    return true; // Keep channel open for async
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

  if (msg.type === "click_at" || msg.type === "type_at" ||
      msg.type === "select_at" || msg.type === "clear_at") {
    const stepNum = msg.step || 0;
    captureAndExecuteAt(msg).then((result) => {
      chrome.runtime.sendMessage(
        { source: "content", type: "action_result", step: stepNum, data: result }
      );
    });
    sendResponse({ source: "content", type: "action_ack" });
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

// --- DOM Reading ---

function readPageState() {
  const elements = [];
  const interactiveSelectors = [
    'input', 'textarea', 'select', 'button',
    'a[href]', '[role="button"]', '[role="link"]',
    '[role="textbox"]', '[role="combobox"]',
    '[onclick]', '[tabindex]',
  ];

  const found = document.querySelectorAll(interactiveSelectors.join(', '));
  found.forEach((el, idx) => {
    if (!isVisible(el)) return;

    elements.push({
      index: idx,
      tag: el.tagName.toLowerCase(),
      type: el.type || null,
      id: el.id || null,
      name: el.name || null,
      role: el.getAttribute('role'),
      ariaLabel: el.getAttribute('aria-label'),
      label: getLabel(el),
      placeholder: el.placeholder || null,
      value: el.value || null,
      text: el.textContent?.trim().substring(0, 200) || null,
      disabled: el.disabled || false,
      rect: getBoundingInfo(el),
    });
  });

  return {
    url: window.location.href,
    title: document.title,
    timestamp: new Date().toISOString(),
    elementCount: elements.length,
    elements: elements,
  };
}

function isVisible(el) {
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden') return false;
  if (style.opacity === '0') return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
}

function getLabel(el) {
  // Check for associated <label>
  if (el.id) {
    const label = document.querySelector(`label[for="${escapeCSS(el.id)}"]`);
    if (label) return label.textContent.trim();
  }
  // Check parent label
  const parentLabel = el.closest('label');
  if (parentLabel) return parentLabel.textContent.trim();
  // Check aria-labelledby
  const labelledBy = el.getAttribute('aria-labelledby');
  if (labelledBy) {
    const labelEl = document.getElementById(labelledBy);
    if (labelEl) return labelEl.textContent.trim();
  }
  return null;
}

function getBoundingInfo(el) {
  const rect = el.getBoundingClientRect();
  return {
    x: Math.round(rect.x),
    y: Math.round(rect.y),
    width: Math.round(rect.width),
    height: Math.round(rect.height),
  };
}

// --- Action Execution ---

async function executeAction(action) {
  const actionType = action.action_type;
  const target = action.target;

  try {
    // Non-vision actions (navigate/wait/verify/scroll)
    // Element-targeting actions (click/type/select/clear) go through
    // captureAndExecuteAt() via the vision pipeline instead.
    if (actionType === "navigate") {
      return doNavigate(target);
    }
    if (actionType === "wait") {
      return await doWait();
    }
    if (actionType === "verify") {
      return doVerify(target, action.expected_result);
    }
    if (actionType === "scroll") {
      return doScroll();
    }
    return { status: "unknown_action", action_type: actionType };
  } catch (err) {
    return { status: "error", message: err.message };
  }
}

async function doNavigate(target) {
  // Extract URL from target
  const urlMatch = target.match(/https?:\/\/[^\s"']+/);
  const url = urlMatch ? urlMatch[0] : target;

  // If already on this page, pass
  if (window.location.href.startsWith(url) || window.location.origin === url) {
    return { status: "done", action_type: "navigate", note: "already on page" };
  }

  // Open target in a new tab via background script — this ensures activeTabId
  // is updated and content scripts are injected before we return "done".
  // Without this, subsequent steps would be routed to the wrong tab.
  return new Promise((resolve) => {
    chrome.runtime.sendMessage(
      { type: "open_and_activate", url: url },
      (resp) => {
        if (resp && resp.ok) {
          resolve({ status: "done", action_type: "navigate", url: url,
                    note: "opened in new tab, tab ready" });
        } else {
          // Fallback: direct navigation
          window.location.href = url;
          resolve({ status: "done", action_type: "navigate", url: url });
        }
      }
    );
  });
}

async function doWait() {
  // Thin client: wait briefly for page to settle, then return for backend AI validation.
  // The 3s floor ensures the screenshot captures a more realistic page state
  // (not a loading spinner). Backend orchestrator drives the full wait loop.
  await new Promise(r => setTimeout(r, 3000));
  return { status: "done", action_type: "wait",
           note: "screenshot captured for backend AI validation" };
}

function doVerify(target, expectedResult) {
  // Thin client: always return "done" and let backend AI do the real verification.
  // The old keyword-matching approach was fragile — e.g., "All models failed to respond."
  // on the page triggered hasFailed even when the actual response was fine.
  // Backend has rich context (test plan, user prompt, full screenshots) and does a much
  // better job evaluating response quality via vision_validate_response_quality().
  const contentLength = (document.body.innerText || "").trim().length;
  return { status: "done", action_type: "verify",
           note: "screenshot captured for backend AI validation (" + contentLength + " chars on page)" };
}

// escapeCSS is still used by getLabel() for label[for] lookup
function escapeCSS(str) {
  return CSS.escape ? CSS.escape(str) : str.replace(/[!"#$%&'()*+,./:;<=>?@[\\\]^`{|}~]/g, '\\$&');
}

// --- Visual Observation Mode ---

function getSpeedSettings() {
  // Default observation-mode speed (overlay no longer provides speed control)
  return { highlight: 800, afterAction: 400 };
}

function _injectHighlightStyles() {
  if (document.getElementById("testrobin-highlight-styles")) return;
  const style = document.createElement("style");
  style.id = "testrobin-highlight-styles";
  style.textContent = `
    @keyframes testrobin-pulse {
      0% { box-shadow: 0 0 0 3px rgba(0, 200, 255, 0.7); }
      50% { box-shadow: 0 0 0 6px rgba(0, 200, 255, 0.3); }
      100% { box-shadow: 0 0 0 3px rgba(0, 200, 255, 0.7); }
    }
    .testrobin-highlight {
      outline: 2px solid #00c8ff !important;
      outline-offset: 2px !important;
      animation: testrobin-pulse 0.6s ease-in-out 2 !important;
      transition: outline 0.2s ease !important;
    }
    .testrobin-highlight-success {
      outline: 2px solid #19875480 !important;
      outline-offset: 2px !important;
    }
    #testrobin-cursor {
      position: fixed;
      width: 20px;
      height: 20px;
      border-radius: 50%;
      background: rgba(0, 200, 255, 0.5);
      border: 2px solid #00c8ff;
      pointer-events: none;
      z-index: 2147483646;
      transition: all 0.4s cubic-bezier(0.25, 0.1, 0.25, 1);
      opacity: 0;
    }
    #testrobin-cursor.visible { opacity: 1; }
    #testrobin-cursor.click {
      transform: scale(0.6);
      background: rgba(0, 200, 255, 0.8);
    }
  `;
  document.head.appendChild(style);
}

function _getCursor() {
  let cursor = document.getElementById("testrobin-cursor");
  if (!cursor) {
    cursor = document.createElement("div");
    cursor.id = "testrobin-cursor";
    document.body.appendChild(cursor);
  }
  return cursor;
}

async function highlightElement(el) {
  _injectHighlightStyles();

  // Smooth scroll to element
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  await new Promise(r => setTimeout(r, 300));

  // Move visual cursor to element
  const rect = el.getBoundingClientRect();
  const cursor = _getCursor();
  cursor.style.left = (rect.left + rect.width / 2 - 10) + "px";
  cursor.style.top = (rect.top + rect.height / 2 - 10) + "px";
  cursor.classList.add("visible");

  // Highlight the element
  el.classList.add("testrobin-highlight");

  // Pause so user can see what will be acted on
  const speed = getSpeedSettings();
  await new Promise(r => setTimeout(r, speed.highlight));
}

function removeHighlight(el) {
  el.classList.remove("testrobin-highlight");
  el.classList.add("testrobin-highlight-success");
  const cursor = document.getElementById("testrobin-cursor");
  if (cursor) cursor.classList.remove("visible");
  // Clean up after animation
  setTimeout(() => {
    el.classList.remove("testrobin-highlight-success");
  }, 1000);
}

async function animateClick(el) {
  const cursor = _getCursor();
  cursor.classList.add("click");
  await new Promise(r => setTimeout(r, 150));
  cursor.classList.remove("click");
}

// --- DOM Actions ---

function doClick(el) {
  el.focus();
  // Full pointer + mouse event sequence for React 18 / Vue / Angular compatibility
  // React 18 uses pointer events for event delegation
  const rect = el.getBoundingClientRect();
  const cx = rect.left + rect.width / 2;
  const cy = rect.top + rect.height / 2;
  const opts = { bubbles: true, cancelable: true, view: window,
                 clientX: cx, clientY: cy };
  el.dispatchEvent(new PointerEvent('pointerdown', { ...opts, pointerId: 1 }));
  el.dispatchEvent(new MouseEvent('mousedown', opts));
  el.dispatchEvent(new PointerEvent('pointerup', { ...opts, pointerId: 1 }));
  el.dispatchEvent(new MouseEvent('mouseup', opts));
  el.dispatchEvent(new MouseEvent('click', opts));
  return { status: "done", action_type: "click" };
}

function doType(el, value) {
  if (!value && value !== "") {
    return { status: "failed", action_type: "type", note: "no value provided to type" };
  }

  // Find the actual typeable element — vision coordinates may hit a wrapper or child
  let target = el;
  const tag = el.tagName.toLowerCase();
  if (tag !== "input" && tag !== "textarea" && !el.isContentEditable) {
    // Look for input/textarea/contenteditable inside
    const inner = el.querySelector("input, textarea, [contenteditable]");
    if (inner) {
      target = inner;
    } else {
      // Walk UP to find contenteditable parent (e.g., clicked <p> inside contenteditable div)
      let parent = el.parentElement;
      while (parent && parent !== document.body) {
        if (parent.isContentEditable) { target = parent; break; }
        parent = parent.parentElement;
      }
      // Last resort: use whatever element has focus after the click
      if (target === el) {
        const active = document.activeElement;
        if (active && active !== document.body && active !== el) {
          target = active;
        }
      }
    }
  }

  target.focus();
  // Small delay for React to register focus
  return new Promise((resolve) => {
    setTimeout(() => {
      // Use execCommand('insertText') — fires native events that React's
      // event delegation listens for, updating internal fiber state.
      if (target.select) target.select(); // select all to replace existing text
      const ok = document.execCommand("insertText", false, value);

      if (!ok) {
        // Fallback for edge cases where execCommand is not supported
        setNativeValue(target, value);
        target.dispatchEvent(new InputEvent('input', {
          bubbles: true, cancelable: true, inputType: 'insertText', data: value
        }));
        target.dispatchEvent(new Event('change', { bubbles: true }));
      }

      // Final fallback: if value still didn't appear, try keyboard events
      const currentVal = target.value || target.textContent || "";
      if (!currentVal.includes(value)) {
        // Simulate keypress events character by character
        for (const char of value) {
          target.dispatchEvent(new KeyboardEvent('keydown', { key: char, bubbles: true }));
          target.dispatchEvent(new KeyboardEvent('keypress', { key: char, bubbles: true }));
          target.dispatchEvent(new InputEvent('input', {
            bubbles: true, inputType: 'insertText', data: char
          }));
          target.dispatchEvent(new KeyboardEvent('keyup', { key: char, bubbles: true }));
        }
      }

      resolve({ status: "done", action_type: "type", value: value,
                targetTag: target.tagName, targetId: target.id || "" });
    }, 100);
  });
}

function doScroll() {
  // Scroll down by one viewport height (generic scroll action)
  window.scrollBy(0, window.innerHeight);
  return { status: "done", action_type: "scroll" };
}

function doSelect(el, value) {
  el.focus();
  setNativeValue(el, value);
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { status: "done", action_type: "select", value: value };
}

function doClear(el) {
  el.focus();
  setNativeValue(el, '');
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { status: "done", action_type: "clear" };
}

function setNativeValue(el, value) {
  const setter = Object.getOwnPropertyDescriptor(
    Object.getPrototypeOf(el), 'value'
  )?.set;
  if (setter) {
    setter.call(el, value);
  } else {
    el.value = value;
  }
}

// --- Screenshot + Execute ---

async function captureAndExecute(action, stepNum) {
  const actionType = action.action_type;

  // Wait actions: skip before screenshot (nothing changes during a sleep).
  if (actionType === "wait") {
    const result = await executeAction(action);
    const afterShot = await requestScreenshot();
    const afterDom = readPageState();
    result.evidence = {
      before_screenshot: null,
      after_screenshot: afterShot,
      before_dom: null,
      after_dom: { url: afterDom.url, elementCount: afterDom.elementCount },
      timestamp: new Date().toISOString(),
    };
    return result;
  }

  // Non-element actions (navigate/verify/scroll) — no highlight needed.
  // Element-targeting actions go through captureAndExecuteAt() via vision.
  const beforeShot = await requestScreenshot();
  const beforeDom = readPageState();
  const result = await executeAction(action);

  const afterShot = await requestScreenshot();
  const afterDom = readPageState();
  result.evidence = {
    before_screenshot: beforeShot,
    after_screenshot: afterShot,
    before_dom: { url: beforeDom.url, elementCount: beforeDom.elementCount },
    after_dom: { url: afterDom.url, elementCount: afterDom.elementCount },
    timestamp: new Date().toISOString(),
  };
  return result;
}

function requestScreenshot() {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type: "capture_screenshot" }, (resp) => {
      resolve(resp?.screenshot || null);
    });
  });
}

// --- Coordinate-Based Actions (Vision V2) ---

async function captureAndExecuteAt(msg) {
  const x = msg.x, y = msg.y;

  // Validate coordinates are within viewport
  if (typeof x !== "number" || typeof y !== "number" ||
      x < 0 || y < 0 || x > window.innerWidth || y > window.innerHeight) {
    return { status: "error", note: `Coordinates out of bounds: (${x}, ${y})` };
  }

  try {
    const el = document.elementFromPoint(x, y);
    if (!el) {
      return { status: "element_not_found", note: `No element at (${x}, ${y})` };
    }

    const speed = getSpeedSettings();
    if (speed.highlight > 0) await highlightElement(el);
    const beforeShot = await requestScreenshot();
    const beforeDom = readPageState();

    let result;
    if (msg.type === "click_at") {
      result = doClick(el);
      if (speed.highlight > 0) await animateClick(el);
    } else if (msg.type === "type_at") {
      doClick(el);  // focus first
      result = doType(el, msg.value);
    } else if (msg.type === "select_at") {
      result = doSelect(el, msg.value);
    } else if (msg.type === "clear_at") {
      result = doClear(el);
    } else {
      return { status: "error", note: `Unknown coordinate action: ${msg.type}` };
    }

    removeHighlight(el);
    await new Promise(r => setTimeout(r, speed.afterAction));
    const afterShot = await requestScreenshot();
    const afterDom = readPageState();
    result.evidence = {
      before_screenshot: beforeShot,
      after_screenshot: afterShot,
      before_dom: { url: beforeDom.url, elementCount: beforeDom.elementCount },
      after_dom: { url: afterDom.url, elementCount: afterDom.elementCount },
      timestamp: new Date().toISOString(),
    };
    return result;
  } catch (err) {
    return { status: "error", note: `captureAndExecuteAt failed: ${err.message}` };
  }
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

console.log("[TestRobin] Content script loaded on", window.location.href);
