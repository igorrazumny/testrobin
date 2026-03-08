/**
 * TestRobin Background Service Worker
 *
 * Manages WebSocket connection to backend and routes messages
 * between backend and content scripts.
 */

const DEFAULT_WS_URL = "ws://localhost:8100/ws";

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
  chrome.tabs.sendMessage(activeTabId, msg);
}

// Listen for messages from content scripts and popup
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "set_active_tab") {
    activeTabId = sender.tab ? sender.tab.id : msg.tabId;
    console.log("[TestRobin] Active tab set:", activeTabId);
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

// --- Screenshot Capture ---

async function captureScreenshot() {
  if (!activeTabId) return null;
  try {
    const dataUrl = await chrome.tabs.captureVisibleTab(null, {
      format: "png",
    });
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
