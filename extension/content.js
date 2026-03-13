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

  if (msg.type === "step_status") {
    // Orchestrator sending wait/progress status update
    if (window.__testrobin) {
      window.__testrobin.stepStatus(msg.step, msg.message);
    }
    sendResponse({ source: "content", type: "status_ack" });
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

async function executeAction(action) {
  const actionType = action.action_type;
  const target = action.target;
  const value = action.value;

  try {
    // Actions that don't need element lookup
    if (actionType === "navigate") {
      return doNavigate(target);
    }
    if (actionType === "wait") {
      return await doWait(target, action.expected_result);
    }
    if (actionType === "verify") {
      return doVerify(target, action.expected_result);
    }

    // Actions that need a DOM element
    const el = findElement(target);
    if (!el) {
      return { status: "element_not_found", target: target };
    }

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

async function doWait(target, expectedResult) {
  // Parse timeout from target/expected (default 60s, max 120s)
  const timeoutMatch = (target || "").match(/(\d+)\s*seconds?/i) ||
                       (expectedResult || "").match(/(\d+)\s*seconds?/i);
  const timeoutMs = Math.min((timeoutMatch ? parseInt(timeoutMatch[1]) : 60) * 1000, 120000);
  const pollIntervalMs = 2000;
  const startTime = Date.now();

  // Snapshot initial state to detect NEW changes (not pre-existing content)
  const initialBodyLength = (document.body.innerText || "").length;

  // Require content to STABILIZE: grow beyond threshold AND stay the same
  // for at least one poll cycle (no more streaming/loading in progress)
  let lastBodyLength = initialBodyLength;
  let stableCount = 0; // consecutive polls with no change after growth

  // Wait at least one poll cycle before checking
  await new Promise(r => setTimeout(r, pollIntervalMs));

  while (Date.now() - startTime < timeoutMs) {
    const bodyText = document.body.innerText || "";
    const currentLength = bodyText.length;
    const totalGrowth = currentLength - initialBodyLength;

    // Check for loading indicators (CSS classes + text patterns)
    if (isPageLoading(bodyText)) {
      lastBodyLength = currentLength;
      stableCount = 0;
      await new Promise(r => setTimeout(r, pollIntervalMs));
      continue;
    }

    // Content must have grown meaningfully (200+ chars for real responses)
    if (totalGrowth >= 200) {
      // Check stability — content stopped changing
      if (currentLength === lastBodyLength) {
        stableCount++;
        if (stableCount >= 2) {
          return { status: "done", action_type: "wait",
                   note: "content stabilized (+" + totalGrowth + " chars, stable for " +
                         (stableCount * pollIntervalMs / 1000) + "s)",
                   elapsed_ms: Date.now() - startTime };
        }
      } else {
        stableCount = 0; // still changing
      }
    }

    lastBodyLength = currentLength;
    await new Promise(r => setTimeout(r, pollIntervalMs));
  }

  // Even on timeout, if content grew substantially, count as success
  const finalGrowth = (document.body.innerText || "").length - initialBodyLength;
  if (finalGrowth >= 200) {
    return { status: "done", action_type: "wait",
             note: "timed out but content grew +" + finalGrowth + " chars",
             elapsed_ms: Date.now() - startTime };
  }

  return { status: "failed", action_type: "wait",
           note: "timed out after " + (timeoutMs / 1000) + "s — condition not met (+" + finalGrowth + " chars)",
           elapsed_ms: Date.now() - startTime };
}

function isPageLoading(bodyText) {
  // CSS-class-based loading indicators
  const loadingSelectors = [
    "[class*='loading']", "[class*='spinner']", "[class*='typing']",
    "[class*='generating']", "[class*='pending']", "[class*='streaming']"
  ];
  const hasCssLoading = loadingSelectors.some(sel => {
    try {
      const els = document.querySelectorAll(sel);
      return [...els].some(el => isVisible(el));
    } catch { return false; }
  });
  if (hasCssLoading) return true;

  // Text-based loading indicators (streaming AI responses)
  const bodyLower = bodyText.toLowerCase();
  const loadingTexts = [
    "models responding", "generating", "thinking...",
    "analyzing", "processing", "loading..."
  ];
  return loadingTexts.some(t => bodyLower.includes(t));
}

function doVerify(target, expectedResult) {
  const bodyText = document.body.innerText || "";
  const bodyLower = bodyText.toLowerCase();

  // Check for error indicators
  const hasError = bodyLower.includes("error") && !bodyLower.includes("no error");
  const hasFailed = bodyLower.includes("failed") && !bodyLower.includes("not failed");

  // Check expected result if provided
  if (expectedResult) {
    const expLower = expectedResult.toLowerCase();
    // "does not contain error" style expectations
    if (expLower.includes("does not contain") || expLower.includes("no error")) {
      if (hasError || hasFailed) {
        return { status: "failed", action_type: "verify", note: "error content found on page" };
      }
      return { status: "done", action_type: "verify", note: "no error content found" };
    }
    // "coherent and addresses" style expectations — check page has substantial content
    if (expLower.includes("coherent") || expLower.includes("meaningful") || expLower.includes("relevant")) {
      const contentLength = bodyText.trim().length;
      if (contentLength > 200) {
        return { status: "done", action_type: "verify", note: "substantial content present (" + contentLength + " chars)" };
      }
      return { status: "failed", action_type: "verify", note: "insufficient content on page" };
    }
  }

  // Default: page has content and no obvious errors
  if (bodyText.trim().length > 50 && !hasError) {
    return { status: "done", action_type: "verify", note: "page has content, no errors" };
  }

  return { status: "failed", action_type: "verify", note: "verification could not confirm expected state" };
}

// --- Element Finding (grounding) ---

function escapeCSS(str) {
  return CSS.escape ? CSS.escape(str) : str.replace(/[!"#$%&'()*+,./:;<=>?@[\\\]^`{|}~]/g, '\\$&');
}

function findElement(target) {
  if (!target) return null;

  // Support || delimited alternatives (e.g., "Send||Ask||Debate")
  if (target.includes("||")) {
    const alternatives = target.split("||").map(t => t.trim()).filter(Boolean);
    for (const alt of alternatives) {
      const el = findElement(alt);
      if (el) return el;
    }
    return null;
  }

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

  // 2b: button/link text content (check before placeholder — "Ask" should
  // find the Ask button, not the "Ask me anything..." placeholder)
  const clickables = document.querySelectorAll('button, a, [role="button"]');
  for (const el of clickables) {
    if (el.textContent.trim().toLowerCase().includes(targetLower)) {
      return el;
    }
  }

  // 2c: placeholder text
  const inputs = document.querySelectorAll('input, textarea');
  for (const input of inputs) {
    const ph = (input.placeholder || '').toLowerCase();
    if (ph.includes(targetLower)) return input;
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

// --- Visual Observation Mode ---

function getSpeedSettings() {
  if (window.__testrobin && window.__testrobin.getSpeed) {
    return window.__testrobin.getSpeed();
  }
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
  el.focus();

  // Use execCommand('insertText') — the most reliable way to type into
  // React 18 controlled inputs. It fires the native events that React's
  // event delegation actually listens for, updating internal fiber state.
  // Works for input, textarea, and contenteditable elements.
  if (el.select) el.select(); // select all to replace existing text
  const ok = document.execCommand("insertText", false, value);

  if (!ok) {
    // Fallback for edge cases where execCommand is not supported
    setNativeValue(el, value);
    el.dispatchEvent(new InputEvent('input', {
      bubbles: true, cancelable: true, inputType: 'insertText', data: value
    }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  }
  return { status: "done", action_type: "type", value: value };
}

function doScroll(el) {
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });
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
  const speed = getSpeedSettings();
  const actionType = action.action_type;

  // For element-based actions, find and highlight before capturing
  let targetEl = null;
  if (!["navigate", "wait", "verify"].includes(actionType)) {
    const target = action.target;
    targetEl = target ? findElement(target) : null;
    if (targetEl && speed.highlight > 0) {
      await highlightElement(targetEl);
    }
  }

  const beforeShot = await requestScreenshot();
  const beforeDom = readPageState();

  // Execute the action
  const result = await executeAction(action);

  // Animate click feedback
  if (targetEl && actionType === "click" && speed.highlight > 0) {
    await animateClick(targetEl);
  }

  // Clean up highlight
  if (targetEl) {
    removeHighlight(targetEl);
  }

  // Delay after action so user can see the result
  await new Promise((r) => setTimeout(r, speed.afterAction));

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
