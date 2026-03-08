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
  const targetLower = target.toLowerCase();
  const safe = escapeCSS(target);

  // Level 1: Semantic selectors (fast, deterministic)

  // 1a: Direct CSS selector (if target looks like one)
  if (target.startsWith('#') || target.startsWith('.') || target.startsWith('[')) {
    try {
      const el = document.querySelector(target);
      if (el) return el;
    } catch (e) { /* invalid selector, continue */ }
  }

  // 1b: data-testid (testing best practice)
  const byTestId = document.querySelector(`[data-testid="${safe}"]`);
  if (byTestId) return byTestId;

  // 1c: aria-label (accessibility)
  try {
    const byAria = document.querySelector(`[aria-label="${safe}"]`);
    if (byAria) return byAria;
  } catch (e) { /* continue */ }

  // 1d: title attribute
  const byTitle = document.querySelector(`[title="${safe}"]`);
  if (byTitle) return byTitle;

  // 1e: role-based queries
  const roles = ['textbox', 'button', 'combobox', 'checkbox', 'radio', 'link'];
  for (const role of roles) {
    const candidates = document.querySelectorAll(`[role="${role}"]`);
    for (const el of candidates) {
      const label = el.getAttribute('aria-label') || el.textContent?.trim() || '';
      if (label.toLowerCase().includes(targetLower)) return el;
    }
  }

  // 1f: name attribute
  const named = document.querySelectorAll('[name]');
  for (const el of named) {
    if (el.name.toLowerCase().includes(targetLower)) return el;
  }

  // Level 2: Label association

  // 2a: label[for] → associated input
  const labels = document.querySelectorAll('label');
  for (const label of labels) {
    if (label.textContent.trim().toLowerCase().includes(targetLower)) {
      if (label.htmlFor) {
        const input = document.getElementById(label.htmlFor);
        if (input) return input;
      }
      const nested = label.querySelector('input, textarea, select');
      if (nested) return nested;
    }
  }

  // 2b: placeholder text
  const inputs = document.querySelectorAll('input, textarea');
  for (const input of inputs) {
    const ph = (input.placeholder || '').toLowerCase();
    if (ph.includes(targetLower)) return input;
  }

  // 2c: button/link text content
  const clickables = document.querySelectorAll('button, a, [role="button"]');
  for (const el of clickables) {
    if (el.textContent.trim().toLowerCase().includes(targetLower)) {
      return el;
    }
  }

  // Level 3: Text proximity — find visible text, then nearest interactive element

  const match = findByTextProximity(target);
  if (match) return match;

  // Level 4: Fuzzy matching — score all interactive elements, pick best
  const fuzzyMatch = findByFuzzyMatch(target);
  if (fuzzyMatch) return fuzzyMatch;

  return null;
}

function findByTextProximity(target) {
  const targetLower = target.toLowerCase();

  // Walk text nodes to find matching visible text
  const walker = document.createTreeWalker(
    document.body, NodeFilter.SHOW_TEXT,
    { acceptNode: (node) => {
      const text = node.textContent.trim();
      if (!text || text.length > 500) return NodeFilter.FILTER_REJECT;
      if (text.toLowerCase().includes(targetLower)) return NodeFilter.FILTER_ACCEPT;
      return NodeFilter.FILTER_REJECT;
    }},
  );

  let textNode;
  while ((textNode = walker.nextNode())) {
    // Found matching text — look for nearest interactive element
    const parent = textNode.parentElement;
    if (!parent || !isVisible(parent)) continue;

    // Check if parent itself is interactive
    if (isInteractive(parent)) return parent;

    // Check siblings and nearby elements
    const nearby = findNearestInteractive(parent);
    if (nearby) return nearby;
  }
  return null;
}

function findNearestInteractive(startEl) {
  // Check children first
  const child = startEl.querySelector('input, textarea, select, button, a, [role="button"], [role="textbox"]');
  if (child && isVisible(child)) return child;

  // Check parent's children (siblings)
  const parent = startEl.parentElement;
  if (parent) {
    const sibling = parent.querySelector('input, textarea, select, button, a, [role="button"], [role="textbox"]');
    if (sibling && isVisible(sibling)) return sibling;
  }

  // Check grandparent (common in form layouts)
  const grandparent = parent?.parentElement;
  if (grandparent) {
    const nearby = grandparent.querySelector('input, textarea, select, button, a, [role="button"], [role="textbox"]');
    if (nearby && isVisible(nearby)) return nearby;
  }

  return null;
}

function isInteractive(el) {
  const tag = el.tagName.toLowerCase();
  if (['input', 'textarea', 'select', 'button', 'a'].includes(tag)) return true;
  const role = el.getAttribute('role');
  if (['button', 'link', 'textbox', 'combobox', 'checkbox', 'radio'].includes(role)) return true;
  if (el.hasAttribute('onclick') || el.hasAttribute('tabindex')) return true;
  return false;
}

function findByFuzzyMatch(target) {
  const targetLower = target.toLowerCase();
  const targetWords = new Set(targetLower.split(/\s+/).filter(w => w.length > 2));
  if (targetWords.size === 0) return null;

  const interactiveEls = document.querySelectorAll(
    'input, textarea, select, button, a, [role="button"], [role="textbox"], [role="combobox"]'
  );

  let bestEl = null;
  let bestScore = 0.4; // minimum threshold

  for (const el of interactiveEls) {
    if (!isVisible(el)) continue;

    // Collect all text signals for this element
    const signals = [
      el.getAttribute('aria-label') || '',
      el.getAttribute('placeholder') || '',
      el.getAttribute('title') || '',
      el.getAttribute('name') || '',
      el.textContent?.trim().substring(0, 200) || '',
      getLabel(el) || '',
    ].join(' ').toLowerCase();

    const signalWords = new Set(signals.split(/\s+/).filter(w => w.length > 2));
    const overlap = [...targetWords].filter(w => signalWords.has(w));
    const score = overlap.length / targetWords.size;

    if (score > bestScore) {
      bestScore = score;
      bestEl = el;
    }
  }

  return bestEl;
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
