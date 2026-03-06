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
    const result = executeAction(msg.action);
    sendResponse({ source: "content", type: "action_result", data: result });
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
    const label = document.querySelector(`label[for="${el.id}"]`);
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
  // Stub — will be implemented in TR-105
  return { status: "not_implemented", action: action };
}

console.log("[TestRobin] Content script loaded on", window.location.href);
