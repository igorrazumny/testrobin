/**
 * TestRobin Content Script
 *
 * Injected into the target page (e.g., Emerson PKM).
 * Reads DOM, executes actions, captures state.
 */

// Register with background service worker
chrome.runtime.sendMessage({ type: "set_active_tab" });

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
    if (window.__testrobin) {
      window.__testrobin.updateStep(stepNum, "running", msg.action?.target || "");
    }
    // Capture before screenshot, execute, capture after screenshot
    captureAndExecute(msg.action, stepNum).then((result) => {
      if (window.__testrobin) {
        const status = result.status === "done" ? "passed" : "failed";
        window.__testrobin.completeStep(stepNum, status);
      }
      chrome.runtime.sendMessage(
        { source: "content", type: "action_result", step: stepNum, data: result }
      );
    });
    sendResponse({ source: "content", type: "action_ack" });
    return true; // Keep channel open for async
  }

  if (msg.type === "start_run") {
    // Initialize overlay with step list
    if (window.__testrobin) {
      window.__testrobin.startRun(msg.steps || []);
    }
    sendResponse({ source: "content", type: "run_started" });
    return;
  }

  if (msg.type === "finish_run") {
    if (window.__testrobin) {
      window.__testrobin.finishRun(msg.summary || {});
    }
    sendResponse({ source: "content", type: "run_finished" });
    return;
  }

  if (msg.type === "hitl_confirm") {
    // Request user confirmation via overlay
    if (window.__testrobin) {
      window.__testrobin.requestConfirmation(msg.step, msg.prompt).then((decision) => {
        chrome.runtime.sendMessage({
          type: "hitl_response",
          step: msg.step,
          decision: decision,
        });
      });
    }
    sendResponse({ source: "content", type: "hitl_pending" });
    return true; // Keep channel open for async response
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

function executeAction(action) {
  const actionType = action.action_type;
  const target = action.target;
  const value = action.value;

  // Find the target element
  const el = findElement(target);
  if (!el) {
    return { status: "element_not_found", target: target };
  }

  try {
    switch (actionType) {
      case "click":
        return doClick(el);
      case "type":
        return doType(el, value);
      case "scroll":
        return doScroll(el);
      case "select":
        return doSelect(el, value);
      case "clear":
        return doClear(el);
      default:
        return { status: "unknown_action", action_type: actionType };
    }
  } catch (err) {
    return { status: "error", message: err.message };
  }
}

// --- Element Finding (grounding) ---

function escapeCSS(str) {
  return CSS.escape ? CSS.escape(str) : str.replace(/[!"#$%&'()*+,./:;<=>?@[\\\]^`{|}~]/g, '\\$&');
}

function findElement(target) {
  if (!target) return null;
  const safe = escapeCSS(target);

  // Strategy 1: By CSS selector (if target looks like a selector)
  if (target.startsWith('#') || target.startsWith('.') || target.startsWith('[')) {
    try {
      const el = document.querySelector(target);
      if (el) return el;
    } catch (e) { /* invalid selector, continue */ }
  }

  // Strategy 2: By aria-label
  try {
    const byAria = document.querySelector(`[aria-label="${safe}"]`);
    if (byAria) return byAria;
  } catch (e) { /* continue */ }

  // Strategy 3: By label text → associated input
  const labels = document.querySelectorAll('label');
  for (const label of labels) {
    if (label.textContent.trim().toLowerCase().includes(target.toLowerCase())) {
      if (label.htmlFor) {
        const input = document.getElementById(label.htmlFor);
        if (input) return input;
      }
      const nested = label.querySelector('input, textarea, select');
      if (nested) return nested;
    }
  }

  // Strategy 4: By placeholder text (text search, no CSS injection)
  const inputs = document.querySelectorAll('input, textarea');
  for (const input of inputs) {
    const ph = (input.placeholder || '').toLowerCase();
    if (ph.includes(target.toLowerCase())) return input;
  }

  // Strategy 5: By button/link text
  const clickables = document.querySelectorAll('button, a, [role="button"]');
  for (const el of clickables) {
    if (el.textContent.trim().toLowerCase().includes(target.toLowerCase())) {
      return el;
    }
  }

  // Strategy 6: By name attribute (text search, no CSS injection)
  const named = document.querySelectorAll('[name]');
  for (const el of named) {
    if (el.name.toLowerCase().includes(target.toLowerCase())) return el;
  }

  return null;
}

// --- DOM Actions ---

function doClick(el) {
  el.scrollIntoView({ behavior: 'instant', block: 'center' });
  el.focus();
  el.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
  return { status: "done", action_type: "click" };
}

function doType(el, value) {
  el.scrollIntoView({ behavior: 'instant', block: 'center' });
  el.focus();
  setNativeValue(el, value);
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { status: "done", action_type: "type", value: value };
}

function doScroll(el) {
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  return { status: "done", action_type: "scroll" };
}

function doSelect(el, value) {
  el.scrollIntoView({ behavior: 'instant', block: 'center' });
  el.focus();
  setNativeValue(el, value);
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return { status: "done", action_type: "select", value: value };
}

function doClear(el) {
  el.scrollIntoView({ behavior: 'instant', block: 'center' });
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
  const beforeShot = await requestScreenshot();
  const beforeDom = readPageState();
  const result = executeAction(action);
  // Small delay to let UI update after action
  await new Promise((r) => setTimeout(r, 200));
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

console.log("[TestRobin] Content script loaded on", window.location.href);
