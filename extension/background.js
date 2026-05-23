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
let runLocked = false;  // When true, reject set_active_tab from content scripts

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
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  intentionalDisconnect = false;

  const url = await getWsUrl();
  ws = new WebSocket(url);

  ws.onopen = () => {
    console.log("[TestRobin] Connected to backend");
    // remoteLog starts working after ws is open
    setTimeout(() => remoteLog("info", "Extension connected, activeTabId:", activeTabId), 500);
    sendToBackend({ type: "register", session_id: sessionId });
    updateStatusDot("#4CAF50");
    // REQ-038: after reconnect (e.g., post-deploy revision swap), the
    // service worker may have been unloaded and content scripts haven't
    // re-fired set_active_tab. Probe for an active tab so the next
    // take_screenshot has a valid target without user-initiated reconnect.
    if (!runLocked && !activeTabId) {
      recoverActiveTabId().then((id) => {
        if (id) remoteLog("info", "Reconnect recovered activeTabId:", id);
      }).catch(() => {});
    }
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
      remoteLog("info", "Received from backend:", msg.type, msg.step != null ? `step=${msg.step}` : "");
      // Lock activeTabId during a run to prevent hijacking.
      // Always lock unconditionally — even if activeTabId is null now,
      // navigate (openAndActivateTab) will set it, and the lock must
      // already be active to prevent content scripts from overriding it.
      if (msg.type === "start_run") {
        runLocked = true;
        // REQ-051 HOTFIX 2026-05-23: reset activeTabId so the FIRST navigate
        // of the run always takes the chrome.windows.create (new-window)
        // branch in openAndActivateTab(). Without this reset, activeTabId
        // is leftover from the popup Connect flow (it points at the
        // dashboard tab itself, set via set_active_tab). The "reuse run-
        // window tab" branch then hijacks the dashboard tab, navigating it
        // to the test URL — exactly the symptom reported 2026-05-23:
        // "the main testrobin window was replaced by the linked page."
        // The reset is safe: there's no run-window yet at start_run, so
        // there's nothing to lose. Subsequent navigates within this run
        // reuse the run-window's tab id (set by openAndActivateTab itself).
        activeTabId = null;
        console.log("[TestRobin] Run started — activeTabId reset, lock active");
      } else if (msg.type === "finish_run") {
        runLocked = false;
        // Defensive cleanup so the next run starts fresh even if start_run
        // reset is ever skipped (it shouldn't be, but cheap insurance).
        activeTabId = null;
        console.log("[TestRobin] Run finished — activeTabId cleared, lock released");
      }

      // Handle navigate directly in background — no content script needed
      if (msg.type === "execute_action" && msg.action && msg.action.action_type === "navigate") {
        const target = msg.action.target || "";
        const urlMatch = target.match(/https?:\/\/[^\s"']+/);
        const url = urlMatch ? urlMatch[0] : target;
        console.log("[TestRobin] Navigate (background):", url);
        openAndActivateTab(url).then((tabId) => {
          sendToBackend({
            source: "content", type: "action_result",
            step: msg.step || 0,
            data: { status: "done", action_type: "navigate", url, note: "opened via background" }
          });
        }).catch((err) => {
          sendToBackend({
            source: "content", type: "action_result",
            step: msg.step || 0,
            data: { status: "failed", action_type: "navigate", error: err.message }
          });
        });
        return;
      }

      // Handle click_at and type_at via Chrome DevTools Protocol — NO DOM
      if (msg.type === "click_at" || msg.type === "type_at" ||
          msg.type === "select_at" || msg.type === "clear_at") {
        const stepNum = msg.step || 0;
        const x = msg.x, y = msg.y;
        remoteLog("info", `${msg.type} at (${x}, ${y}) via DevTools Protocol`);
        handleInputAction(msg).then((result) => {
          sendToBackend({
            source: "content", type: "action_result",
            step: stepNum, data: result,
          });
        }).catch(async (err) => {
          // Debugger detached — re-attach and retry once
          if (err.message && err.message.includes("not attached")) {
            remoteLog("warn", "Debugger detached, re-attaching and retrying");
            debuggerAttached = null;
            try {
              const result = await handleInputAction(msg);
              sendToBackend({ source: "content", type: "action_result", step: stepNum, data: result });
              return;
            } catch (retryErr) {
              remoteLog("error", "Retry failed:", retryErr.message);
            }
          }
          sendToBackend({
            source: "content", type: "action_result",
            step: stepNum,
            data: { status: "failed", action_type: msg.type, error: err.message },
          });
        });
        return;
      }

      // REQ-052: forward show_marker / hide_marker to the active tab's
      // content script. The marker is pure visualization (Shadow DOM,
      // pointer-events:none, MutationObserver-protected); the backend
      // uses it to ask the AI to confirm a proposed click position before
      // dispatching the actual CDP click.
      if (msg.type === "show_marker" || msg.type === "hide_marker") {
        const stepNum = msg.step || 0;
        const forwardToTab = async () => {
          if (!activeTabId) { return { ok: false, error: "no_active_tab" }; }
          try {
            const resp = await chrome.tabs.sendMessage(activeTabId, msg);
            return resp || { ok: true };
          } catch (err) {
            return { ok: false, error: String(err && err.message || err) };
          }
        };
        forwardToTab().then((result) => {
          sendToBackend({
            source: "content", type: "marker_result",
            step: stepNum, data: { kind: msg.type, ...result },
          });
        });
        return;
      }

      // Handle take_screenshot in background if content script not ready
      if (msg.type === "take_screenshot") {
        const stepNum = msg.step || 0;

        // REQ-038: validate activeTabId; recover if stale.
        const validateAndCapture = async () => {
          if (activeTabId) {
            try {
              await chrome.tabs.get(activeTabId);  // throws if tab gone
            } catch {
              remoteLog("warn", "activeTabId", activeTabId, "is stale; recovering");
              activeTabId = null;
            }
          }
          if (!activeTabId) {
            await recoverActiveTabId();
          }
          if (!activeTabId) {
            // No recoverable tab — send a clean failure so the backend
            // doesn't have to wait the full 15s screenshot timeout.
            remoteLog("error", "take_screenshot: no active tab available");
            sendToBackend({
              source: "content", type: "screenshot_result",
              step: stepNum,
              data: { error: "no_active_tab", screenshot: null, viewport: {} },
            });
            return;
          }
          // Try content script first, fall back to background capture.
          try {
            await chrome.tabs.sendMessage(activeTabId, msg);
            return;  // content script handled it
          } catch {
            remoteLog("info", "Content script not ready, capturing from background");
          }
          try {
            const dataUrl = await captureScreenshot();
            const tab = await chrome.tabs.get(activeTabId);
            sendToBackend({
              source: "content", type: "screenshot_result",
              step: stepNum,
              data: {
                screenshot: dataUrl,
                // REQ-048: tab.width/height are CSS pixels (Chrome reports them
                // that way). Hardcoded devicePixelRatio:2 was removed — backend
                // now reads the actual PNG dimensions from the captured bytes
                // and translates coordinates accordingly, so any DPR (1x/2x/3x)
                // works correctly without assumptions baked in here.
                viewport: { width: tab.width || 1024, height: tab.height || 768,
                            scrollX: 0, scrollY: 0 },
              }
            });
          } catch (err) {
            remoteLog("error", "Background screenshot failed:", err.message);
            sendToBackend({
              source: "content", type: "screenshot_result",
              step: stepNum,
              data: { error: err.message, screenshot: null, viewport: {} },
            });
          }
        };
        validateAndCapture();
        return;
      }

      // REQ-037: query DOM ground truth for the currently-focused element.
      // Runs scripting.executeScript in the active tab; on denial / no tab,
      // returns {denied: true, reason}.
      if (msg.type === "query_focused_element") {
        const stepNum = msg.step || 0;
        (async () => {
          if (!activeTabId) await recoverActiveTabId();
          if (!activeTabId) {
            sendToBackend({
              source: "content", type: "query_focused_element_result",
              step: stepNum,
              data: { denied: true, reason: "no_active_tab" },
            });
            return;
          }
          try {
            const results = await chrome.scripting.executeScript({
              target: { tabId: activeTabId },
              func: () => {
                const el = document.activeElement;
                if (!el || el === document.body) {
                  return { tag: "BODY", id: "", name: "", type: "",
                           value: "", placeholder: "", visible: true };
                }
                const r = el.getBoundingClientRect();
                return {
                  tag: el.tagName || "",
                  id: el.id || "",
                  name: el.getAttribute("name") || "",
                  type: el.getAttribute("type") || "",
                  value: typeof el.value === "string"
                    ? el.value.slice(0, 200) : "",
                  placeholder: el.getAttribute("placeholder") || "",
                  visible: r.width > 0 && r.height > 0,
                };
              },
            });
            const data = (results && results[0] && results[0].result) || {
              denied: true, reason: "no_result",
            };
            sendToBackend({
              source: "content", type: "query_focused_element_result",
              step: stepNum, data,
            });
          } catch (err) {
            sendToBackend({
              source: "content", type: "query_focused_element_result",
              step: stepNum,
              data: { denied: true, reason: err.message || "scripting_failed" },
            });
          }
        })();
        return;
      }

      routeToContentScript(msg);
    } catch (err) {
      console.error("[TestRobin] Invalid JSON from backend:", err);
    }
  };

  ws.onclose = () => {
    console.log("[TestRobin] Disconnected from backend");
    runLocked = false;  // Clear lock on disconnect
    updateStatusDot("#F44336");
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

// Forward extension logs to backend via WebSocket
function remoteLog(level, ...args) {
  const message = args.map(a => typeof a === "object" ? JSON.stringify(a) : String(a)).join(" ");
  console[level](message); // still log locally
  sendToBackend({ type: "extension_log", level, message, ts: new Date().toISOString() });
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
    // During a run, only popup (no sender.tab) and openAndActivateTab can change activeTabId
    if (runLocked && sender.tab) {
      console.log("[TestRobin] Ignoring set_active_tab from tab", sender.tab.id,
                   "— run is active, activeTabId locked to", activeTabId);
      sendResponse({ ok: false, reason: "run_locked" });
      return;
    }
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
    const isOpen = ws && ws.readyState === WebSocket.OPEN;
    sendResponse({
      connected: isOpen,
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

  // Navigate: open URL in new tab, wait for load, set as active tab
  if (msg.type === "open_and_activate") {
    openAndActivateTab(msg.url).then((tabId) => {
      sendResponse({ ok: true, tabId: tabId });
    }).catch((err) => {
      console.error("[TestRobin] open_and_activate failed:", err);
      sendResponse({ ok: false, error: err.message });
    });
    return true; // async response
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
      files: ["content.js"],
    });
    console.log("[TestRobin] Content scripts injected into tab", tabId);
  } catch (err) {
    console.warn("[TestRobin] Failed to inject content scripts:", err.message);
  }
}

// --- Tab Navigation ---

async function openAndActivateTab(url) {
  // REQ-051: navigate opens a DEDICATED NEW WINDOW per test run, not a
  // new tab in the current window. Reasons (confirmed 2026-05-22):
  //
  //   1. Visibility: user can keep the dashboard window open AND watch
  //      the test window simultaneously. With same-window-new-tab, the
  //      test tab obscured the dashboard tab; switching back broke
  //      captureVisibleTab because Chrome captures the currently-active
  //      tab in the window (chasing focus + tabs.update rate limit).
  //   2. Capture reliability: the test window has the form tab as its
  //      only tab, always active there. captureVisibleTab(windowId)
  //      always returns the form — no tab-swapping needed.
  //   3. Isolation: the test window doesn't pollute the user's normal
  //      browsing tabs; closing it after a run leaves no debris.
  //   4. No hijacking: previous behavior reused any existing tab with
  //      the same URL (e.g., if user had the form open in their normal
  //      browsing, the test would commandeer it). New-window behavior
  //      never touches the user's other tabs.
  //
  // Subsequent navigate steps within the SAME run reuse the run-window
  // by updating activeTabId's URL — no more new windows per step.
  // Stale activeTabId (window closed mid-run) falls back to a new window.
  let tab;

  // If activeTabId is set from earlier in this run, navigate that tab.
  if (activeTabId) {
    try {
      const existingTab = await chrome.tabs.get(activeTabId);
      await chrome.tabs.update(activeTabId, { url, active: true });
      await chrome.windows.update(existingTab.windowId, { focused: true });
      tab = await chrome.tabs.get(activeTabId);
      console.log("[TestRobin] REQ-051: navigated existing run-tab",
                  activeTabId, "to", url);
    } catch (err) {
      // Tab/window closed mid-run — fall through and open a fresh window.
      console.warn("[TestRobin] REQ-051: stale activeTabId", activeTabId,
                   "(", err && err.message, ") — opening new window");
      activeTabId = null;
    }
  }

  if (!activeTabId) {
    // No run-window yet (first navigate, or fallback). Open dedicated
    // NEW WINDOW for this run, isolated from the user's normal browsing.
    const win = await chrome.windows.create({
      url, focused: true, type: "normal",
    });
    tab = (win.tabs && win.tabs[0]) || null;
    if (!tab) {
      // Defensive: chrome.windows.create usually returns win.tabs[0].
      // If not, find the new window's tab by windowId.
      const tabs = await chrome.tabs.query({ windowId: win.id });
      tab = tabs[0];
    }
    if (!tab) {
      throw new Error("REQ-051: failed to create or locate run-window tab");
    }
    console.log("[TestRobin] REQ-051: opened dedicated run-window", win.id,
                "tab", tab.id, "for", url);
  }

  // Wait for the tab to finish loading
  if (tab.status !== "complete") {
    await new Promise((resolve) => {
      function listener(tabId, info) {
        if (tabId === tab.id && info.status === "complete") {
          chrome.tabs.onUpdated.removeListener(listener);
          resolve();
        }
      }
      chrome.tabs.onUpdated.addListener(listener);
      // Safety timeout: don't wait forever
      setTimeout(() => {
        chrome.tabs.onUpdated.removeListener(listener);
        resolve();
      }, 15000);
    });
  }

  // Set as active tab and inject content scripts
  activeTabId = tab.id;
  await injectContentScripts(tab.id);
  // Allow page to settle (SPA hydration, React rendering, auth redirects)
  await new Promise(r => setTimeout(r, 2000));
  console.log("[TestRobin] Tab ready, activeTabId =", activeTabId);
  return tab.id;
}

// --- Screenshot Capture (serialized to avoid Chrome quota) ---

// Chrome's MAX_CAPTURE_VISIBLE_TAB_CALLS_PER_SECOND is strict.
// Serialize all captures through a single queue to guarantee spacing.
let _captureQueue = Promise.resolve(null);

function captureScreenshot() {
  // Chain onto the queue so only one capture runs at a time
  _captureQueue = _captureQueue.then(() => _doCaptureScreenshot());
  return _captureQueue;
}

async function _doCaptureScreenshot() {
  if (!activeTabId) return null;
  try {
    // Get the target tab's window ID so we capture the correct window
    const tab = await chrome.tabs.get(activeTabId);
    // REQ-059: only call chrome.tabs.update when the target tab is NOT
    // already active in its window. Calling update() too rapidly (e.g. for
    // two captures within a few hundred ms — which happens on every REQ-052
    // confirmation loop) hits Chrome's "Tabs cannot be edited right now
    // (user may be dragging a tab)" error even when no dragging is happening.
    // Skipping the redundant update eliminates the most common path to that
    // error. If we DO need to activate and it fails, retry once after a
    // longer settle delay.
    if (!tab.active) {
      try {
        await chrome.tabs.update(activeTabId, { active: true });
        await new Promise(r => setTimeout(r, 200));
      } catch (err) {
        // "Tabs cannot be edited right now" — wait longer and retry once.
        if (err && err.message && err.message.includes("Tabs cannot be edited")) {
          remoteLog("warn", "tabs.update transient block, retrying after 500ms:", err.message);
          await new Promise(r => setTimeout(r, 500));
          await chrome.tabs.update(activeTabId, { active: true });
          await new Promise(r => setTimeout(r, 200));
        } else {
          throw err;
        }
      }
    }
    // Capture the specific window (not null which uses "current" window)
    const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, {
      format: "png",
    });
    // Mandatory cooldown after capture to stay within Chrome's quota
    await new Promise(r => setTimeout(r, 1200));
    return dataUrl;
  } catch (err) {
    // REQ-059: surface the actual error to backend via remoteLog (was
    // only console.error before — extension-side, invisible in prod logs).
    remoteLog("error", "Screenshot failed:", err && err.message || String(err));
    console.error("[TestRobin] Screenshot failed:", err);
    // Cooldown even on failure to avoid hammering
    await new Promise(r => setTimeout(r, 1200));
    return null;
  }
}

// --- Status dot (small circle on icon corner) ---

// --- Vision-Only Input via Chrome DevTools Protocol ---
// NO DOM manipulation. Real browser input events at pixel coordinates.

let debuggerAttached = null; // tabId of currently attached debugger

async function ensureDebugger(tabId) {
  // Always try to attach — Chrome may have detached silently
  if (debuggerAttached === tabId) {
    // Verify it's still attached by trying a harmless command
    try {
      await chrome.debugger.sendCommand({ tabId }, "Runtime.evaluate", { expression: "1" });
      return; // still attached
    } catch {
      debuggerAttached = null; // was detached, re-attach
    }
  }
  if (debuggerAttached && debuggerAttached !== tabId) {
    try { await chrome.debugger.detach({ tabId: debuggerAttached }); } catch {}
  }
  await chrome.debugger.attach({ tabId }, "1.3");
  debuggerAttached = tabId;
  remoteLog("info", "Debugger attached to tab", tabId);
}

async function cdpSend(method, params) {
  return chrome.debugger.sendCommand({ tabId: debuggerAttached }, method, params);
}

async function handleInputAction(msg) {
  if (!activeTabId) throw new Error("No active tab");
  await ensureDebugger(activeTabId);

  const x = msg.x, y = msg.y;

  if (msg.type === "click_at") {
    // Real mouse click at coordinates
    await cdpSend("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 });
    await cdpSend("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 });
    return { status: "done", action_type: "click", x, y, note: "CDP mouse click" };
  }

  if (msg.type === "type_at") {
    // Click to focus first (skip if coords are 0,0 — means "type at current focus")
    if (x > 0 || y > 0) {
      await cdpSend("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 });
      await cdpSend("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 });
      await new Promise(r => setTimeout(r, 200));
    }

    // Type each character via real keyboard events
    const text = msg.value || "";
    for (const char of text) {
      await cdpSend("Input.dispatchKeyEvent", { type: "keyDown", text: char, key: char, code: `Key${char.toUpperCase()}` });
      await cdpSend("Input.dispatchKeyEvent", { type: "keyUp", key: char, code: `Key${char.toUpperCase()}` });
    }
    return { status: "done", action_type: "type", value: text, note: "CDP keyboard input" };
  }

  if (msg.type === "clear_at") {
    // Click to focus, select all, delete
    await cdpSend("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 });
    await cdpSend("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 });
    await new Promise(r => setTimeout(r, 100));
    // Ctrl+A to select all
    await cdpSend("Input.dispatchKeyEvent", { type: "keyDown", key: "a", code: "KeyA", modifiers: 2 }); // 2 = Ctrl
    await cdpSend("Input.dispatchKeyEvent", { type: "keyUp", key: "a", code: "KeyA", modifiers: 2 });
    // Backspace to delete
    await cdpSend("Input.dispatchKeyEvent", { type: "keyDown", key: "Backspace", code: "Backspace" });
    await cdpSend("Input.dispatchKeyEvent", { type: "keyUp", key: "Backspace", code: "Backspace" });
    return { status: "done", action_type: "clear", note: "CDP select-all + delete" };
  }

  if (msg.type === "select_at") {
    // Click to open dropdown, then type the value
    await cdpSend("Input.dispatchMouseEvent", { type: "mousePressed", x, y, button: "left", clickCount: 1 });
    await cdpSend("Input.dispatchMouseEvent", { type: "mouseReleased", x, y, button: "left", clickCount: 1 });
    return { status: "done", action_type: "select", note: "CDP click (select needs vision for option location)" };
  }
}

// Clean up debugger and active tab when tab closes (REQ-038).
// Without clearing activeTabId, a stale id survives across Cloud Run
// revision swaps and the next take_screenshot fails with
// "No tab with id: NNNN".
chrome.tabs.onRemoved.addListener((tabId) => {
  if (debuggerAttached === tabId) {
    debuggerAttached = null;
  }
  if (activeTabId === tabId && !runLocked) {
    console.log("[TestRobin] activeTabId cleared — tab", tabId, "closed");
    activeTabId = null;
  }
});

// REQ-038: find an active tab to recover from a stale activeTabId.
// Prefers the active tab in the focused window. Returns tabId or null.
async function recoverActiveTabId() {
  if (runLocked) return activeTabId;  // do not change locked tab mid-run
  try {
    const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (tabs && tabs.length > 0 && tabs[0].id) {
      activeTabId = tabs[0].id;
      remoteLog("info", "activeTabId recovered ->", activeTabId);
      return activeTabId;
    }
    const anyActive = await chrome.tabs.query({ active: true });
    if (anyActive && anyActive.length > 0 && anyActive[0].id) {
      activeTabId = anyActive[0].id;
      remoteLog("info", "activeTabId recovered (any window) ->", activeTabId);
      return activeTabId;
    }
  } catch (err) {
    remoteLog("error", "recoverActiveTabId failed:", err.message);
  }
  return null;
}

function updateStatusDot(color) {
  const size = 32;
  const dotRadius = 6;
  const canvas = new OffscreenCanvas(size, size);
  const ctx = canvas.getContext("2d");

  // Load base icon, draw dot on top
  fetch(chrome.runtime.getURL("icons/icon32.png"))
    .then(r => r.blob())
    .then(blob => createImageBitmap(blob))
    .then(img => {
      ctx.drawImage(img, 0, 0, size, size);
      // Small dot in bottom-right corner
      ctx.beginPath();
      ctx.arc(size - dotRadius - 1, size - dotRadius - 1, dotRadius, 0, 2 * Math.PI);
      ctx.fillStyle = color;
      ctx.fill();
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 1;
      ctx.stroke();
      const imageData = ctx.getImageData(0, 0, size, size);
      chrome.action.setIcon({ imageData: { 32: imageData } });
    });
  // Clear any badge text
  chrome.action.setBadgeText({ text: "" });
}

// Start disconnected
updateStatusDot("#F44336");
