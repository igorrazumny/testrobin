/**
 * TestRobin Background Service Worker
 *
 * Manages WebSocket connection to backend and routes messages
 * between backend and content scripts.
 */

const DEFAULT_WS_URL = "wss://testrobin.9robots.ai/ws";

let ws = null;
let activeTabId = null;
let sessionId = crypto.randomUUID();
let intentionalDisconnect = false;

async function getWsUrl() {
  try {
    const { backendWsUrl } = await chrome.storage.local.get("backendWsUrl");
    return backendWsUrl || DEFAULT_WS_URL;
  } catch {
    return DEFAULT_WS_URL;
  }
}

// --- WebSocket Connection ---

async function connect() {
  if (ws && ws.readyState === WebSocket.OPEN) return;
  intentionalDisconnect = false;

  const url = await getWsUrl();
  ws = new WebSocket(url);

  ws.onopen = () => {
    console.log("[TestRobin] Connected to backend");
    sendToBackend({ type: "register", session_id: sessionId });
    updateBadge("ON", "#4CAF50");
    // Keep MV3 service worker alive with periodic pings
    if (typeof _keepAlive !== "undefined") clearInterval(_keepAlive);
    globalThis._keepAlive = setInterval(() => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: "ping" }));
      }
    }, 20000);
  };

  ws.onmessage = (event) => {
    try {
      const msg = JSON.parse(event.data);
      console.log("[TestRobin] Received:", msg.type);
      routeToContentScript(msg);
    } catch (err) {
      console.error("[TestRobin] Invalid JSON from backend:", err);
    }
  };

  ws.onclose = () => {
    console.log("[TestRobin] Disconnected from backend");
    updateBadge("OFF", "#F44336");
    if (typeof _keepAlive !== "undefined") clearInterval(globalThis._keepAlive);
    if (!intentionalDisconnect) {
      setTimeout(connect, 3000);
    }
  };

  ws.onerror = (err) => {
    console.error("[TestRobin] WebSocket error:", err);
    ws.close();
  };
}

function sendToBackend(msg) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(msg));
  } else {
    console.warn("[TestRobin] Not connected, message dropped:", msg.type);
  }
}

// --- Content Script Communication ---

function routeToContentScript(msg) {
  if (!activeTabId) {
    console.warn("[TestRobin] No active tab set, cannot route message");
    return;
  }
  chrome.tabs.sendMessage(activeTabId, msg).catch((err) => {
    console.warn("[TestRobin] Failed to route to tab", activeTabId, ":", err.message);
  });
}

// Listen for messages from content scripts and popup
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "set_active_tab") {
    activeTabId = sender.tab ? sender.tab.id : msg.tabId;
    console.log("[TestRobin] Active tab set:", activeTabId);
    // Re-inject content scripts to ensure fresh connection after extension reload
    if (activeTabId) {
      injectContentScripts(activeTabId);
    }
    sendResponse({ ok: true });
    return;
  }

  if (msg.type === "connect") {
    connect();
    sendResponse({ ok: true });
    return;
  }

  if (msg.type === "disconnect") {
    intentionalDisconnect = true;
    if (ws) ws.close();
    sendResponse({ ok: true });
    return;
  }

  if (msg.type === "get_status") {
    sendResponse({
      connected: ws && ws.readyState === WebSocket.OPEN,
      activeTabId: activeTabId,
      sessionId: sessionId,
    });
    return;
  }

  // Screenshot capture (async — must return true)
  if (msg.type === "capture_screenshot") {
    captureScreenshot().then((dataUrl) => {
      sendResponse({ screenshot: dataUrl });
    });
    return true;
  }

  // Forward content script results to backend
  if (msg.source === "content") {
    sendToBackend(msg);
    sendResponse({ ok: true });
    return;
  }
});

// --- Content Script Injection ---

async function injectContentScripts(tabId) {
  try {
    // Check if content script is already alive on this tab
    const response = await chrome.tabs.sendMessage(tabId, { type: "ping" })
      .catch(() => null);
    if (response && response.type === "pong") {
      console.log("[TestRobin] Content script already active on tab", tabId);
      return;
    }
  } catch {
    // No response — need to inject
  }

  try {
    await chrome.scripting.executeScript({
      target: { tabId: tabId },
      files: ["overlay.js", "content.js"],
    });
    console.log("[TestRobin] Content scripts injected into tab", tabId);
  } catch (err) {
    console.warn("[TestRobin] Failed to inject content scripts:", err.message);
  }
}

// --- Screenshot Capture (throttled to avoid Chrome quota) ---

let _lastCapture = 0;
const _MIN_CAPTURE_INTERVAL = 1000; // Chrome allows ~2 captures/sec

async function captureScreenshot() {
  if (!activeTabId) return null;
  try {
    // Throttle: wait if last capture was too recent
    const now = Date.now();
    const elapsed = now - _lastCapture;
    if (elapsed < _MIN_CAPTURE_INTERVAL) {
      await new Promise(r => setTimeout(r, _MIN_CAPTURE_INTERVAL - elapsed));
    }

    // Ensure the target tab is visible before capture
    await chrome.tabs.update(activeTabId, { active: true });
    await new Promise(r => setTimeout(r, 150));
    const dataUrl = await chrome.tabs.captureVisibleTab(null, {
      format: "png",
    });
    _lastCapture = Date.now();
    return dataUrl;
  } catch (err) {
    console.error("[TestRobin] Screenshot failed:", err);
    return null;
  }
}

// --- Badge ---

function updateBadge(text, color) {
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
}

// Start disconnected
updateBadge("OFF", "#F44336");
