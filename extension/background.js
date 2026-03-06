/**
 * TestRobin Background Service Worker
 *
 * Manages WebSocket connection to backend and routes messages
 * between backend and content scripts.
 */

const BACKEND_WS_URL = "ws://localhost:8100/ws";

let ws = null;
let activeTabId = null;
let sessionId = crypto.randomUUID();

// --- WebSocket Connection ---

function connect() {
  if (ws && ws.readyState === WebSocket.OPEN) return;

  ws = new WebSocket(BACKEND_WS_URL);

  ws.onopen = () => {
    console.log("[TestRobin] Connected to backend");
    // Register with backend
    sendToBackend({ type: "register", session_id: sessionId });
    updateBadge("ON", "#4CAF50");
  };

  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    console.log("[TestRobin] Received:", msg.type);
    routeToContentScript(msg);
  };

  ws.onclose = () => {
    console.log("[TestRobin] Disconnected from backend");
    updateBadge("OFF", "#F44336");
    // Reconnect after 3 seconds
    setTimeout(connect, 3000);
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

// Expose screenshot to content script requests
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "capture_screenshot") {
    captureScreenshot().then((dataUrl) => {
      sendResponse({ screenshot: dataUrl });
    });
    return true; // async response
  }
});

// --- Badge ---

function updateBadge(text, color) {
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
}

// Start disconnected
updateBadge("OFF", "#F44336");
