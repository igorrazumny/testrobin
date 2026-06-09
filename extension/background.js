/**
 * TestRobin Background Service Worker
 *
 * REQ-062: extension owns a dedicated test-window from start_run.
 * The window's testWindowId + testTabId are the ONLY surface identifiers
 * for the run — used for chrome.tabs.captureVisibleTab, CDP click/type,
 * Shadow-DOM marker injection, and content-script injection. The
 * dashboard tab is no longer tracked by the extension; activeTabId /
 * runLocked / set_active_tab listener / recoverActiveTabId all deleted.
 *
 * Manages WebSocket connection to backend and routes messages
 * between backend and the run-owned test tab.
 */

const DEFAULT_WS_URL = "wss://testrobin.9robots.ai/ws";

// REQ-467: 2s timeout wrapper on chrome.tabs.sendMessage
// for marker forwards. A wedged content script (listener alive but never
// replies) would otherwise hang the confirmation loop indefinitely.
const MARKER_TIMEOUT_MS = 2000;

let ws = null;
let sessionId = crypto.randomUUID();
let intentionalDisconnect = false;
let _connecting = false;  // REQ-580: guards the async window inside connect() (see connect())

// REQ-062: per-run window ownership. Both null between runs.
let testWindowId = null;
let testTabId = null;

// REQ-062: runReady is a promise that resolves once start_run's
// chrome.windows.create completes. All action handlers await this so
// messages arriving between start_run and window-create wait for the
// tab to exist rather than failing with no_active_tab.
let runReady = Promise.resolve();

async function getWsUrl() {
  try {
    const { backendWsUrl } = await chrome.storage.local.get("backendWsUrl");
    return backendWsUrl || DEFAULT_WS_URL;
  } catch {
    return DEFAULT_WS_URL;
  }
}

// --- WebSocket Connection ---

// CONTRACT (REQ-580): connect() is FIRE-AND-FORGET. Concurrent callers (and a caller hitting
// the OPEN/CONNECTING or _connecting guard) return early WITHOUT establishing/awaiting the
// socket. Callers MUST NOT assume `ws` is ready after `connect()` — never `await connect()`
// expecting a usable socket. Outbound messages go through sendToBackend, which BUFFERS while
// non-OPEN and `_flushWsBuffer()` delivers them on ws.onopen. All current callers comply
// (the onclose 3s timer, the send-path reconnect kick, and initial load all call `connect()`
// fire-and-forget).
async function connect() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  // REQ-580: a SECOND, synchronous guard. connect() `await`s getWsUrl() BEFORE it assigns
  // `ws`, so without this two near-simultaneous callers (e.g. the REQ-578 reconnect kick
  // firing on every send while the socket is briefly CLOSED) could both pass the readyState
  // guard above during the await and each create a WebSocket -> duplicate competing
  // connections. The flag is set before the await and cleared in finally once `ws` is
  // assigned (or on failure), after which the readyState guard covers subsequent callers.
  if (_connecting) return;
  _connecting = true;
  intentionalDisconnect = false;

  let url;
  try {
    url = await getWsUrl();
    ws = new WebSocket(url);
  } finally {
    _connecting = false;
  }

  ws.onopen = () => {
    console.log("[TestRobin] Connected to backend");
    setTimeout(() => remoteLog("info", "Extension connected, testTabId:", testTabId), 500);
    sendToBackend({ type: "register", session_id: sessionId });
    // REQ-470: flush any messages buffered during the WS handshake
    _flushWsBuffer();
    updateStatusDot("#4CAF50");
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

      // REQ-062: on start_run, open the dedicated test window. All
      // downstream action handlers await runReady so messages that arrive
      // between start_run and chrome.windows.create completion are
      // serialized correctly.
      if (msg.type === "start_run") {
        runReady = (async () => {
          try {
            const win = await chrome.windows.create({
              url: "about:blank",
              focused: true,
              // REQ-580: create the test window as a POPUP (app-style, no tab strip), NOT a
              // normal browser window. On a MANAGED corporate Chrome, an enterprise
              // merge/consolidate-windows policy moves a new NORMAL window's tab into the
              // user's main window, leaving ours empty -> Chrome auto-closes it ->
              // onRemoved -> run aborts (confirmed via chrome.windows.getAll diagnostic on
              // the work laptop: the test tab was found sitting in the main window). A popup
              // is treated as a separate app and is left alone by that policy. Explicit
              // 1280x1024 (matches SCREENSHOT_MAX_EDGE=1280, desktop-class viewport so target
              // pages don't hit responsive/mobile breakpoints) instead of Chrome's variable
              // default popup size.
              type: "popup",
              width: 1280,
              height: 1024,
            });
            testWindowId = win.id;
            const tab = (win.tabs && win.tabs[0]) || null;
            if (!tab) {
              const tabs = await chrome.tabs.query({ windowId: win.id });
              testTabId = tabs && tabs[0] ? tabs[0].id : null;
            } else {
              testTabId = tab.id;
            }
            if (!testTabId) {
              throw new Error("REQ-062: chrome.windows.create returned no tab");
            }
            // REQ-062: wait for the tab to be capture-ready by
            // observing chrome.tabs.onUpdated status==="complete" rather than
            // a hardcoded 200ms sleep. about:blank typically loads instantly,
            // but this is the structurally correct way to know "ready."
            // Safety timeout: 2s — if Chrome never fires "complete," proceed
            // anyway so the run can attempt its first screenshot.
            await new Promise((resolve) => {
              let resolved = false;
              const done = () => {
                if (resolved) return;
                resolved = true;
                chrome.tabs.onUpdated.removeListener(listener);
                resolve();
              };
              function listener(updTabId, info) {
                if (updTabId === testTabId && info.status === "complete") {
                  done();
                }
              }
              // Check current status first — about:blank may already be complete
              chrome.tabs.get(testTabId).then((t) => {
                if (t.status === "complete") {
                  done();
                } else {
                  chrome.tabs.onUpdated.addListener(listener);
                }
              }).catch(done);
              setTimeout(done, 2000);
            });
            console.log("[TestRobin] REQ-062: test window opened",
                        "windowId=" + testWindowId, "tabId=" + testTabId);
          } catch (err) {
            // Don't leave runReady in a "rejected forever" state — handlers
            // await it. Notify backend; clear IDs so downstream handlers
            // get clean no_test_tab errors instead of hanging.
            remoteLog("error", "REQ-062 start_run window create failed:", err.message);
            testWindowId = null;
            testTabId = null;
            sendToBackend({ type: "run_aborted", reason: "window_create_failed", error: err.message });
            // Re-resolve (not re-reject) so awaiters proceed and individually
            // fail-fast on testTabId === null rather than awaiting forever.
          }
        })();
        return;
      } else if (msg.type === "finish_run") {
        // Clear the run-owned IDs; leave the window open for user inspection.
        console.log("[TestRobin] Run finished — test window left open for inspection",
                    "windowId=" + testWindowId, "tabId=" + testTabId);
        testWindowId = null;
        testTabId = null;
        return;
      }

      // Handle navigate directly in background — no content script needed.
      // REQ-062: navigate is now a simple update of the run-owned tab.
      if (msg.type === "execute_action" && msg.action && msg.action.action_type === "navigate") {
        const target = msg.action.target || "";
        const urlMatch = target.match(/https?:\/\/[^\s"']+/);
        const url = urlMatch ? urlMatch[0] : target;
        console.log("[TestRobin] Navigate (background):", url);
        (async () => {
          try {
            await runReady;
            await openAndActivateTab(url);
            sendToBackend({
              source: "content", type: "action_result",
              step: msg.step || 0,
              data: { status: "done", action_type: "navigate", url, note: "opened via background" }
            });
          } catch (err) {
            sendToBackend({
              source: "content", type: "action_result",
              step: msg.step || 0,
              data: { status: "failed", action_type: "navigate", error: err.message }
            });
          }
        })();
        return;
      }

      // Handle click_at and type_at via Chrome DevTools Protocol — NO DOM
      if (msg.type === "click_at" || msg.type === "type_at" ||
          msg.type === "select_at" || msg.type === "clear_at") {
        const stepNum = msg.step || 0;
        const x = msg.x, y = msg.y;
        remoteLog("info", `${msg.type} at (${x}, ${y}) via DevTools Protocol`);
        (async () => {
          try {
            await runReady;
            const result = await handleInputAction(msg);
            sendToBackend({
              source: "content", type: "action_result",
              step: stepNum, data: result,
            });
          } catch (err) {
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
            // Preserve the structured error
            // code (set by _resolveSpecialKey for REQ-477 whitespace
            // near-misses). Standard JS Error serialization over WS would
            // drop custom .code property, breaking REQ-464's correction-
            // turn machinery which needs the code to classify the failure.
            sendToBackend({
              source: "content", type: "action_result",
              step: stepNum,
              data: {
                status: "failed",
                action_type: msg.type,
                error: err.message,
                code: err.code || "ExtensionError",
              },
            });
          }
        })();
        return;
      }

      // REQ-052: forward show_marker / hide_marker to the run-owned tab.
      if (msg.type === "show_marker" || msg.type === "hide_marker") {
        const stepNum = msg.step || 0;
        const forwardToTab = async () => {
          await runReady;
          if (!testTabId) { return { ok: false, error: "no_test_tab" }; }
          // REQ-432: defensively re-inject content scripts before forwarding.
          // Google Forms (and other SPAs) transition pages via JS state
          // changes that don't trigger our chrome.tabs.update inject hook,
          // so the content script from page 1 may be missing on page 2.
          // injectContentScripts is idempotent: pings first, only injects
          // if no pong. Fast path when content script alive; safe-recovery
          // when lost. Verified 2026-05-24 by failure on page 2 star click.
          try {
            await injectContentScripts(testTabId);
          } catch (err) {
            // REQ-432: don't swallow silently. Log
            // so a hung step can be diagnosed from extension console
            // and backend logs. Inject failure still shouldn't block —
            // sendMessage below will return a clean error if needed.
            // errStr handles Error/object/primitive without "[object Object]".
            remoteLog("warn", "REQ-432 inject before " + (msg && msg.type || "marker") +
              " failed (continuing): " + errStr(err));
          }
          try {
            // REQ-467 mandates a bounded wait on sendMessage so a
            // wedged content script (listener alive but never replies) can't
            // hang the confirmation loop indefinitely. Promise.race against
            // MARKER_TIMEOUT_MS surfaces the wedge as a recoverable error.
            // Clear the timeout when sendMessage resolves first,
            // otherwise the unhandled rejection fires 1950ms after a successful
            // 50ms sendMessage and floods the SW console with `unhandledrejection`
            // on every marker call.
            let timeoutId = null;
            const resp = await Promise.race([
              chrome.tabs.sendMessage(testTabId, msg).finally(() => {
                if (timeoutId !== null) clearTimeout(timeoutId);
              }),
              new Promise((_, reject) => {
                timeoutId = setTimeout(
                  () => reject(new Error("sendMessage_timeout_" + MARKER_TIMEOUT_MS + "ms")),
                  MARKER_TIMEOUT_MS,
                );
              }),
            ]);
            // REQ-467: when a click triggers a navigation,
            // the content script is torn down between the show_marker that
            // landed and our follow-up hide_marker. chrome.tabs.sendMessage
            // returns `undefined` in that case (no listener available).
            // Treat that as a successful no-op for hide_marker only — the
            // page already wiped the marker. For show_marker an undefined
            // response IS a failure to report.
            if (resp === undefined) {
              if (msg.type === "hide_marker") {
                return { ok: true, note: "content_script_absent" };
              }
              return { ok: false, error: "no_response_from_content_script" };
            }
            return resp;
          } catch (err) {
            // Same logic as above for the thrown variant (some Chrome
            // versions throw rather than returning undefined).
            const errStr2 = String(err && err.message || err);
            // hide_marker is cleanup — it must never fail
            // a step. Treat ANY error (timeout, channel-closed, receiving-
            // end-missing, navigation tear-down) as a content_script_absent
            // signal so the confirmation loop proceeds. show_marker still
            // surfaces errors normally so genuine failures are visible.
            if (msg.type === "hide_marker") {
              return { ok: true, note: "content_script_absent", reason: errStr2 };
            }
            return { ok: false, error: errStr2 };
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

      // REQ-062: take_screenshot reads the run-owned tab. No active-tab
      // probing, no recoverActiveTabId — testTabId is the only target.
      if (msg.type === "take_screenshot") {
        const stepNum = msg.step || 0;
        (async () => {
          await runReady;
          if (!testTabId) {
            remoteLog("error", "take_screenshot: no test tab (run not started?)");
            sendToBackend({
              source: "content", type: "screenshot_result",
              step: stepNum,
              data: { error: "no_test_tab", screenshot: null, viewport: {} },
            });
            return;
          }
          try {
            // REQ-466: capture screenshot + read viewport metrics in tight
            // sequence so the model sees image-dims and viewport-dims from
            // (close to) the same frame.  True atomicity across two browser
            // APIs is impossible but the post-capture read is required
            // 'minimal-skew bundling' — the only thing that could change
            // between is layout reflow, which the screenshot already
            // captured.  Sequence: screenshot first, metrics second.
            const dataUrl = await captureScreenshot();
            const metrics = await _readViewportMetrics(testTabId);
            const tab = await chrome.tabs.get(testTabId);
            const dataUrlLen = dataUrl ? dataUrl.length : "null";
            remoteLog("info", "REQ-425 take_screenshot step=" + stepNum +
                      " responding: dataUrl_len=" + dataUrlLen +
                      " tabId=" + testTabId + " windowId=" + testWindowId +
                      " tab.url=" + (tab && tab.url ? tab.url.slice(0, 60) : "?"));
            // Build viewport payload — prefer live executeScript metrics,
            // fall back to chrome.tabs.get bounds if executeScript failed
            // (CSP / restricted page / executeScript not permitted).
            const viewport = metrics ? {
              width: metrics.innerWidth,
              height: metrics.innerHeight,
              scrollX: metrics.scrollX,
              scrollY: metrics.scrollY,
              pageWidth: metrics.pageWidth,
              pageHeight: metrics.pageHeight,
              devicePixelRatio: metrics.devicePixelRatio,
              visualViewport: metrics.visualViewport,
            } : {
              width: tab.width || 1024, height: tab.height || 768,
              scrollX: 0, scrollY: 0,
              devicePixelRatio: 1, visualViewport: null,
              metricsError: "executeScript_failed",
            };
            sendToBackend({
              source: "content", type: "screenshot_result",
              step: stepNum,
              data: { screenshot: dataUrl, viewport },
            });
          } catch (err) {
            remoteLog("error", "Background screenshot failed:", err.message);
            sendToBackend({
              source: "content", type: "screenshot_result",
              step: stepNum,
              data: { error: err.message, screenshot: null, viewport: {} },
            });
          }
        })();
        return;
      }

      // REQ-528 (2026-05-31): query_focused_element handler removed —
      // the get_focused_element tool is gone from the backend per the
      // vision-only architecture (REQ-529). Any stale backend send of
      // query_focused_element falls through silently here.

      // REQ-432: dispatcher-level safety net. Any
      // async handler reached from here is fire-and-forget; an unhandled
      // rejection would terminate the MV3 service worker. Attaching
      // .catch(remoteLog) here permanently immunizes the dispatcher
      // against rejections from ANY async handler, not just
      // routeToContentScript. Sync handlers above already returned;
      // only fall-through async paths reach this line.
      const dispatched = routeToContentScript(msg);
      if (dispatched && typeof dispatched.catch === "function") {
        dispatched.catch((err) => {
          remoteLog("error",
            "REQ-432 dispatcher caught unhandled rejection from handler for " +
            (msg && msg.type || "unknown") + ": " + errStr(err));
        });
      }
    } catch (err) {
      console.error("[TestRobin] Invalid JSON from backend:", err);
    }
  };

  ws.onclose = () => {
    console.log("[TestRobin] Disconnected from backend");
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

// REQ-470: buffer messages while WS is connecting so an
// injection_failed (or any other message) emitted during the handshake race
// isn't silently dropped. Flush on WS open. Bounded to avoid unbounded growth
// if WS never connects.
//
// Hardening:
//   - Buffer overflow uses console.error (not warn) + dropCounter so the
//     drop is loud, not silent.
//   - Flush failures DROP the offending message (no unshift to head) — head-
//     of-line blocking would freeze every subsequent buffered message behind
//     one bad packet. The dropped message is logged at error level for the
//     post-mortem trail.
const _wsSendBuffer = [];
const _WS_BUFFER_MAX = 256;
let _wsBufferDropCount = 0;
let _wsFlushFailCount = 0;

function sendToBackend(msg) {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify(msg));
    return;
  }
  // REQ-578: buffer on ANY non-OPEN state (CONNECTING / CLOSING / CLOSED / no socket) so a
  // TRANSIENT WS drop mid-run doesn't LOSE the message — it's resent when the auto-reconnect
  // re-opens (ws.onopen -> _flushWsBuffer). Previously CLOSING/CLOSED dropped the message, so a
  // screenshot sent the instant the socket blipped was lost and the backend stalled waiting
  // for it -> the run aborted (run f07f223b, step 37 captured but never delivered).
  if (_wsSendBuffer.length < _WS_BUFFER_MAX) {
    _wsSendBuffer.push(msg);
  } else {
    _wsBufferDropCount++;
    console.error("[TestRobin] REQ-470/578 WS buffer overflow (cap=" + _WS_BUFFER_MAX +
                  ") dropping:", msg.type, "total_dropped=" + _wsBufferDropCount);
  }
  // Kick a reconnect now if the socket is gone (don't wait for the onclose 3s timer).
  // connect() guards against double-connect, so this is safe whether or not a reconnect is
  // already scheduled/in-flight. CONNECTING is left alone — onopen will flush.
  if (!intentionalDisconnect && (!ws || ws.readyState === WebSocket.CLOSED)) {
    connect();
  }
}

function _flushWsBuffer() {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  while (_wsSendBuffer.length > 0) {
    const msg = _wsSendBuffer.shift();
    try {
      ws.send(JSON.stringify(msg));
    } catch (err) {
      _wsFlushFailCount++;
      // DROP failed message (no unshift head-of-line blocking).
      // A failed send on an OPEN socket means the message itself is bad
      // (oversized? malformed?) or the socket transitioned mid-flush. Either
      // way, putting the message back at the head would freeze the rest of
      // the buffer behind one bad packet.
      console.error("[TestRobin] REQ-470 WS flush dropped (no head-of-line blocking):",
                    msg.type, "err=" + String(err), "total_fail=" + _wsFlushFailCount);
    }
  }
}

// REQ-432: errStr is hoisted ABOVE remoteLog so remoteLog can
// use it. Handles Error/object/primitive/null without producing
// "[object Object]" in log lines.
//
// NOTE: scripts/test_extension_errstr.sh extracts this function via an
// awk brace-counter. Keep the function body brace-balanced and avoid
// raw "{" or "}" inside strings/comments that would confuse the counter.
function errStr(e) {
  if (e == null) return "unknown";
  if (e instanceof Error) return e.message || String(e);
  if (typeof e === "object") {
    try { return JSON.stringify(e); } catch (_) { return String(e); }
  }
  return String(e);
}

// Forward extension logs to backend via WebSocket. REQ-432: route
// Error/object args through errStr so callers don't have to do it manually
// and so stray .stack-less objects don't render as "[object Object]".
function remoteLog(level, ...args) {
  const message = args.map(a => {
    if (a == null) return "unknown";
    if (a instanceof Error) return errStr(a);
    if (typeof a === "object") return errStr(a);
    return String(a);
  }).join(" ");
  // REQ-432: defensive level fallback so a typo'd level
  // (e.g. "wanring") cannot crash the dispatcher. Valid levels match
  // console method names; anything else routes to error so the line
  // is still visible. originalLevel is preserved for backend telemetry
  // so typos surface in Cloud Logs as a fixable pattern.
  const safeLevel = (typeof console[level] === "function") ? level : "error";
  // REQ-432: wrap both console + sendToBackend in try/catch
  // — they're the dispatcher's safety net, so they MUST NOT throw and
  // re-trigger the unhandled rejection they exist to prevent.
  try { console[safeLevel](message); } catch (_) { /* never throw from logger */ }
  try {
    sendToBackend({
      type: "extension_log",
      level: safeLevel,
      originalLevel: level,
      message,
      ts: new Date().toISOString(),
    });
  } catch (_) { /* WS dead or backend dropped — silent is correct here */ }
}

// --- Content Script Communication ---

async function routeToContentScript(msg) {
  // REQ-432: wrap the whole body in try/catch so an
  // unhandled rejection from this async function — invoked fire-and-forget
  // by the WS onmessage listener — cannot crash the service worker.
  // runReady is structurally guaranteed to RESOLVE (start_run IIFE catches
  // its own errors), but a future refactor must not be allowed to silently
  // re-introduce the crash path.
  try {
    // REQ-432: gate on runReady like the marker path,
    // so a backend message that arrives during extension startup waits
    // for chrome.windows.create instead of racing testTabId === null.
    await runReady;
    if (!testTabId) {
      console.warn("[TestRobin] No test tab set, cannot route message");
      return;
    }
    // REQ-432: same defensive re-inject as the show_marker/
    // hide_marker path. Any backend → content-script message can hit
    // a wiped content script after a Google-Forms-style SPA transition.
    const msgType = (msg && msg.type) || "unknown";
    try {
      await injectContentScripts(testTabId);
    } catch (err) {
      remoteLog("warn", "REQ-432 inject before route " + msgType +
        " failed (continuing): " + errStr(err));
    }
    chrome.tabs.sendMessage(testTabId, msg).catch((err) => {
      // REQ-432: route this through remoteLog too so backend Cloud
      // Logs see the final send failure, not just the extension console.
      remoteLog("warn", "REQ-432 route " + msgType +
        " sendMessage failed: " + errStr(err));
    });
  } catch (err) {
    // Last-resort guard — should be unreachable given the inner catches.
    remoteLog("error", "REQ-432 routeToContentScript unexpected failure: " +
      errStr(err));
  }
}

// Listen for messages from content scripts and popup.
// REQ-062: set_active_tab is intentionally NOT handled — the extension
// no longer tracks dashboard tabs. content.js may still send it on page
// load; we just ignore it.
chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg.type === "set_active_tab") {
    // REQ-062: no-op. content.js auto-fires this on every page load
    // (legacy from REQ-038 recovery). We respond ok:true so content.js
    // treats it as a normal acknowledgement rather than an error to log.
    // The dashboard tab id is intentionally not stored — testTabId is
    // set ONLY by start_run's chrome.windows.create.
    sendResponse({ ok: true, note: "deprecated_req062" });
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
      testWindowId: testWindowId,
      testTabId: testTabId,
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

  // Navigate: only valid inside an active run (testTabId must be set)
  if (msg.type === "open_and_activate") {
    openAndActivateTab(msg.url).then((tabId) => {
      sendResponse({ ok: true, tabId: tabId });
    }).catch((err) => {
      console.error("[TestRobin] open_and_activate failed:", err);
      sendResponse({ ok: false, error: err.message });
    });
    return true;
  }

  // REQ-475 Step 3: content.js exhausted window + container scrolling and
  // requests a focus-independent CDP mouseWheel at the probe coordinates.
  // We dispatch the wheel here (only background.js has chrome.debugger access),
  // wait for settle, then synthesize a scroll_result so the orchestrator's
  // _validate_scroll_progress sees a unified shape (method=wheel or
  // method=none).  The actual "did pixels change?" check lives in the
  // orchestrator's existing vision pipeline — Step 3 only reports that the
  // wheel WAS dispatched at the requested coords.
  if (msg.source === "content" && msg.type === "scroll_needs_wheel") {
    _trDoCdpWheel(msg).catch(err => {
      console.error("[TestRobin] REQ-475 Step 3 CDP wheel threw:", err);
      sendToBackend({
        source: "content", type: "scroll_result", step: msg.step,
        data: { changed: false, method: "none", error: String(err) },
      });
    });
    sendResponse({ ok: true });
    return;
  }

  if (msg.source === "content") {
    sendToBackend(msg);
    sendResponse({ ok: true });
    return;
  }
});

// REQ-475 Step 3: CDP mouseWheel fallback. Focus-independent — works
// regardless of which element has keyboard focus (textarea, contenteditable),
// which is why this layer exists at all (a Trix editor blocked
// PageDown).  Coords are CSS pixels at probe point × DPR
// (CDP Input.dispatchMouseEvent expects device pixels on Retina displays).
async function _trDoCdpWheel(msg) {
  if (!testTabId) {
    sendToBackend({
      source: "content", type: "scroll_result", step: msg.step,
      data: { changed: false, method: "none", error: "no testTabId" },
    });
    return;
  }
  await ensureDebugger(testTabId);
  const dir = msg.direction || "down";
  // Probe coordinates must be viewport-relative (CSS pixels
  // in the visible viewport). The previous fallback to scrollX/scrollY+100
  // produced page-relative coords that miss the viewport entirely on a
  // scrolled page. Per the 'no silent defaults' rule, fail loudly if the
  // probe is missing — content.js should always supply it from the
  // Step-2 probe loop.
  const probeX = msg.data?.probeX;
  const probeY = msg.data?.probeY;
  if (typeof probeX !== "number" || typeof probeY !== "number") {
    sendToBackend({
      source: "content", type: "scroll_result", step: msg.step,
      data: {
        changed: false, method: "none",
        error: "REQ-475 Step 3: no probe coords from content.js",
      },
    });
    return;
  }
  let deltaX = 0, deltaY = 0;
  if (dir === "down") deltaY = 600;
  else if (dir === "up") deltaY = -600;
  else if (dir === "right") deltaX = 600;
  else if (dir === "left") deltaX = -600;

  // Capture pre/post window scroll position
  // via chrome.scripting.executeScript so we can verify progress and
  // emit the SCROLL_NO_PROGRESS sentinel when the wheel did nothing.
  // Without this, the orchestrator gets a hardcoded changed:true and
  // the false-pass bug REQ-475 fixes re-appears at Step 3.
  const readScroll = async () => {
    try {
      const [res] = await chrome.scripting.executeScript({
        target: { tabId: testTabId },
        func: () => ({ x: Math.round(window.scrollX), y: Math.round(window.scrollY) }),
      });
      return res && res.result ? res.result : null;
    } catch {
      return null;
    }
  };
  const before = await readScroll();

  await cdpSend("Input.dispatchMouseEvent", {
    type: "mouseWheel",
    x: probeX, y: probeY,
    deltaX, deltaY,
    pointerType: "mouse",
  });
  // Settle window — wheel events animate in some sites.
  await new Promise(r => setTimeout(r, 300));

  const after = await readScroll();
  // Distinguish "measurement failed" from "no progress".
  // If executeScript failed (restricted page, MV3 quirk), before/after
  // are null — we cannot infer wheel_dispatched (which implies "internal
  // container may have scrolled, orchestrator should vision-verify").
  // Emit method="none" with an error code so the orchestrator's
  // SCROLL_NO_PROGRESS gate treats it as cascade-exhausted, not as
  // "needs vision diff".
  if (!before || !after) {
    sendToBackend({
      source: "content", type: "scroll_result", step: msg.step,
      data: {
        changed: false, method: "none",
        error: "REQ-475 Step 3: scroll-position measurement failed",
        probeX, probeY,
      },
    });
    return;
  }
  // Window scrollY may not change if the wheel scrolled an internal
  // container (the very case this fallback exists for). In that case,
  // emit method="wheel_dispatched" so the orchestrator vision diff
  // (PR 4 REQ-455) decides. If window scrollY did move > 4px in the
  // REQUESTED direction, the page itself responded — method="wheel".
  // Per-axis check (was OR across both axes), so a page
  // that consumes a vertical wheel event to drive a horizontal carousel
  // doesn't falsely register as a successful vertical scroll.
  const TR_THRESHOLD = 4;
  const verticalRequest = (dir === "up" || dir === "down");
  const windowMoved = verticalRequest
    ? Math.abs(after.y - before.y) > TR_THRESHOLD
    : Math.abs(after.x - before.x) > TR_THRESHOLD;
  sendToBackend({
    source: "content", type: "scroll_result", step: msg.step,
    data: {
      // changed:true only when window actually moved; "wheel_dispatched"
      // is changed:false so SCROLL_NO_PROGRESS fires and orchestrator
      // can run its own vision diff to decide.
      changed: windowMoved,
      method: windowMoved ? "wheel" : "wheel_dispatched",
      probeX, probeY,
      scrollX: after.x, scrollY: after.y,
      deltaY: after.y - before.y,
      deltaX: after.x - before.x,
    },
  });
}

// --- Content Script Injection ---

// REQ-470 item 4 contract:
//   Returns { ok: true, alreadyActive?: bool } on success.
//   Returns { ok: false, code: "injection_failed", url, attempts, error } on failure.
// Previous shape had {error: "injection_failed", cause: errMsg}
// which was inconsistent with the WS-payload shape (error: errMsg). Renamed to
// {code, error} so error always means "underlying error message" and code is
// the categorical reason — same key always means same thing.
// The current callers don't read the return yet (they relied on the WS
// injection_failed message), but the contract is explicit so REQ-459 (PR 3)
// orchestrator-side handling can switch to direct return inspection without
// touching this file again.
async function injectContentScripts(tabId) {
  let needsClear = false;
  try {
    const response = await chrome.tabs.sendMessage(tabId, { type: "ping" })
      .catch(() => null);
    if (response && response.type === "pong") {
      console.log("[TestRobin] Content script already active on tab", tabId,
                  "version=" + (response.version || "unknown"));
      return { ok: true, alreadyActive: true };
    }
    // No pong but onMessage was reachable means a previous content.js was
    // present but didn't answer ping → likely the listener crashed while the
    // REQ-473 __testrobin_loaded flag stayed true, blocking re-injection.
    needsClear = (response === null);
  } catch {
    // No response — need to inject; default to clearing to be safe
    needsClear = true;
  }

  // REQ-473 recovery: if the previous content.js's listener died while
  // window.__testrobin_loaded === true, the singleton guard would block
  // re-injection and leave the tab dead. Clear the flag FIRST so the new
  // injection executes properly.
  if (needsClear) {
    try {
      await chrome.scripting.executeScript({
        target: { tabId: tabId },
        func: () => { delete window.__testrobin_loaded; },
      });
    } catch (err) {
      // Restricted scheme (chrome://, devtools://) or tab gone — log at debug.
      // The actual injection below will fail with the same error and be
      // surfaced via REQ-470 (when that lands).
      const msg = String(err && err.message || err);
      if (msg.includes("chrome://") || msg.includes("devtools://") ||
          msg.includes("Cannot access")) {
        console.log("[TestRobin] REQ-473 flag-clear skipped (restricted scheme):", msg);
      } else {
        console.warn("[TestRobin] REQ-473 flag-clear failed (continuing):", msg);
      }
    }
  }

  // REQ-470: surface injection failures to backend with one ~200ms retry for
  // transient SPA-navigation races. After retry, fail definitively and emit
  // injection_failed so the orchestrator can classify (restricted scheme →
  // TargetError; valid page → InfraError; classification logic lands with
  // REQ-459 in PR 3, this just surfaces the signal).
  const MAX_INJECT_ATTEMPTS = 2;
  const INJECT_RETRY_MS = 200;
  let lastErr = null;
  let tabUrl = null;
  try { const t = await chrome.tabs.get(tabId); tabUrl = t.url || null; } catch { /* tab gone */ }
  for (let attempt = 1; attempt <= MAX_INJECT_ATTEMPTS; attempt++) {
    try {
      await chrome.scripting.executeScript({
        target: { tabId: tabId },
        files: ["content.js"],
      });
      console.log("[TestRobin] Content scripts injected into tab", tabId,
                  attempt > 1 ? `(attempt ${attempt})` : "");
      return { ok: true, alreadyActive: false };
    } catch (err) {
      lastErr = err;
      if (attempt < MAX_INJECT_ATTEMPTS) {
        await new Promise(r => setTimeout(r, INJECT_RETRY_MS));
        continue;
      }
    }
  }

  // Both attempts failed — surface to backend. sendToBackend handles the
  // WS-not-connected case by buffering (REQ-470; if buffer
  // not yet present, message is dropped — acceptable since orchestrator
  // will time out and the next pre-push REQ-470 implementation will add the
  // buffer). The backend orchestrator classifies by URL scheme.
  const errMsg = String(lastErr && lastErr.message || lastErr);
  console.warn("[TestRobin] REQ-470 content.js injection failed after",
               MAX_INJECT_ATTEMPTS, "attempts:", errMsg, "url=" + tabUrl);
  try {
    if (typeof sendToBackend === "function") {
      sendToBackend({
        source: "extension",
        type: "injection_failed",
        tabId: tabId,
        url: tabUrl,
        error: errMsg,
        // REQ-470 spec mandates `stage: "initial" | "retry"`. We only emit
        // after both attempts have failed, so the stage is always "retry"
        // `attempts` is retained as diagnostic context.
        stage: "retry",
        attempts: MAX_INJECT_ATTEMPTS,
      });
    }
  } catch (e) {
    console.warn("[TestRobin] REQ-470 sendToBackend(injection_failed) failed:", e);
  }
  return {
    ok: false,
    code: "injection_failed",
    url: tabUrl,
    attempts: MAX_INJECT_ATTEMPTS,
    error: errMsg,
  };
}

// --- Tab Navigation ---
// REQ-062: simplified to a plain tab update. The run-owned window/tab
// were created at start_run; navigate just updates the existing tab's URL.

async function openAndActivateTab(url) {
  if (!testTabId) {
    throw new Error("REQ-062: openAndActivateTab called before start_run created the test window");
  }
  await chrome.tabs.update(testTabId, { url, active: true });
  await chrome.windows.update(testWindowId, { focused: true });
  console.log("[TestRobin] REQ-062: navigated test tab", testTabId, "to", url);
  // Wait for the tab to finish loading
  const tab = await chrome.tabs.get(testTabId);
  if (tab.status !== "complete") {
    await new Promise((resolve) => {
      function listener(tabId, info) {
        if (tabId === testTabId && info.status === "complete") {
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
  await injectContentScripts(testTabId);
  // Allow page to settle (SPA hydration, React rendering, auth redirects)
  await new Promise(r => setTimeout(r, 2000));
  console.log("[TestRobin] Tab ready, testTabId =", testTabId);
  return testTabId;
}

// --- Screenshot Capture (serialized to avoid Chrome quota) ---

let _captureQueue = Promise.resolve(null);

function captureScreenshot() {
  _captureQueue = _captureQueue.then(() => _doCaptureScreenshot());
  return _captureQueue;
}

async function _doCaptureScreenshot() {
  if (!testTabId || !testWindowId) {
    // REQ-425 diag: this silent-null return was a suspected path; logging.
    remoteLog("info", "REQ-425 _doCaptureScreenshot: testTabId/testWindowId null at entry " +
              "(testTabId=" + testTabId + " testWindowId=" + testWindowId + ")");
    return null;
  }
  try {
    const tab = await chrome.tabs.get(testTabId);
    // REQ-062: pre-emptive synthesis for about:blank / chrome://.
    // CDP Page.captureScreenshot also returns empty/broken data on these.
    if (!tab.url || tab.url === "about:blank" || tab.url.startsWith("chrome://")) {
      remoteLog("info", "capture not applicable to '" + (tab.url || "") +
                "'; returning synthetic blank PNG");
      const blank = await makeBlankPng(tab.width || 1024, tab.height || 768);
      await new Promise(r => setTimeout(r, 1200));
      return blank;
    }

    // REQ-465: CDP Page.captureScreenshot ONLY. captureVisibleTab was the
    // historic fast-path but had two architectural defects:
    //   1. It targets the active tab in the window, not the run's testTabId.
    //      A popup or target=_blank link silently captured the wrong tab
    //      while CDP clicks still landed on testTabId.
    //   2. It includes the OS scrollbar in the image, breaking REQ-461 image-
    //      to-CSS coordinate mapping.
    // CDP targets the specific tab regardless of window focus and excludes
    // the scrollbar. The 'no fallback' policy means a
    // CDP failure raises InfraError — no silent path that would feed
    // corrupted dimensions to the model.
    let dataUrl = null;
    try {
      await ensureDebugger(testTabId);
      const result = await chrome.debugger.sendCommand(
        { tabId: testTabId }, "Page.captureScreenshot",
        { format: "png", captureBeyondViewport: false, fromSurface: true }
      );
      if (result && result.data) {
        dataUrl = "data:image/png;base64," + result.data;
        remoteLog("info", "REQ-465 CDP screenshot ok (size=" +
                  result.data.length + " base64 chars)");
      } else {
        // Explicit InfraError-pending log for the interim
        // gap until PR 3 lands REQ-459 dispatch. Without this, a null
        // screenshot reaches the agent silently and causes a confusing
        // failure loop in operator-facing logs.
        remoteLog("error",
                  "REQ-465 CDP screenshot returned no data — null screenshot " +
                  "will reach the agent until PR 3 ships REQ-459 InfraError dispatch");
      }
    } catch (err) {
      remoteLog("error", "REQ-465 CDP Page.captureScreenshot failed " +
                "(InfraError pending PR 3): " +
                (err && err.message || String(err)));
      // Surface to backend so REQ-459 dispatch (PR 3) can classify InfraError.
      // No silent fallback to captureVisibleTab — would re-introduce the
      // scrollbar / wrong-tab bugs this REQ exists to fix.
    }
    // Mandatory cooldown after capture to stay within Chrome's quota
    await new Promise(r => setTimeout(r, 1200));
    return dataUrl;
  } catch (err) {
    remoteLog("error", "Screenshot failed:", err && err.message || String(err));
    console.error("[TestRobin] Screenshot failed:", err);
    await new Promise(r => setTimeout(r, 1200));
    return null;
  }
}

// REQ-466: read viewport metrics via chrome.scripting.executeScript
// (decouples from content.js lifecycle — survives SPA navigation +
// CSP that may block content-script-side message handlers).  Bundled
// with the screenshot result so the orchestrator gets atomic
// image-dims + viewport-dims at one capture moment.
async function _readViewportMetrics(tabId) {
  try {
    const results = await chrome.scripting.executeScript({
      target: { tabId },
      func: () => {
        const vv = window.visualViewport;
        return {
          innerWidth: window.innerWidth,
          innerHeight: window.innerHeight,
          scrollX: Math.round(window.scrollX),
          scrollY: Math.round(window.scrollY),
          pageWidth: document.documentElement.scrollWidth,
          pageHeight: document.documentElement.scrollHeight,
          devicePixelRatio: window.devicePixelRatio || 1,
          visualViewport: vv ? {
            width: vv.width, height: vv.height,
            scale: vv.scale || 1,
            offsetLeft: vv.offsetLeft, offsetTop: vv.offsetTop,
          } : null,
        };
      },
    });
    // On a restricted page executeScript can
    // return [] (no frames execute), and accessing [0].result would throw
    // TypeError that the outer catch would mask as a generic fallback.
    // Guard explicitly so the null return is intentional, not coincidental.
    if (!results || !results.length || !results[0]) return null;
    const result = results[0].result;
    if (!result) return null;
    if (!result.visualViewport) {
      // Default to scale=1 with a warn rather than
      // failing the capture. Older Chrome (<v90) and some embedded views
      // lack the API; the existing innerWidth/innerHeight metrics still
      // suffice for the legacy coord-translation path.
      console.warn("[TestRobin] REQ-466 visualViewport null; defaulting to scale=1");
    }
    return result;
  } catch (err) {
    remoteLog("warn", "REQ-466 viewport metrics read failed: " +
              (err && err.message || String(err)));
    return null;
  }
}

// REQ-062: synthesize a blank white PNG for the agent's
// step-1 screenshot when the test window is still on about:blank
// (Chrome refuses to captureVisibleTab that URL). MV3 service workers
// have OffscreenCanvas + Blob.arrayBuffer; FileReader is unavailable.
async function makeBlankPng(width, height) {
  const w = Math.max(1, Math.min(2048, Math.floor(width)));
  const h = Math.max(1, Math.min(2048, Math.floor(height)));
  const canvas = new OffscreenCanvas(w, h);
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, w, h);
  const blob = await canvas.convertToBlob({ type: "image/png" });
  const buf = await blob.arrayBuffer();
  const bytes = new Uint8Array(buf);
  // btoa needs a binary string, not Uint8Array directly. Use chunking
  // to avoid stack overflow on large arrays (defensive — 2048x2048
  // would be ~4MB which is over the safe arg-spread threshold).
  let binary = "";
  const CHUNK = 0x8000;
  for (let i = 0; i < bytes.length; i += CHUNK) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
  }
  return "data:image/png;base64," + btoa(binary);
}

// --- Vision-Only Input via Chrome DevTools Protocol ---

let debuggerAttached = null;

async function ensureDebugger(tabId) {
  if (debuggerAttached === tabId) {
    try {
      await chrome.debugger.sendCommand({ tabId }, "Runtime.evaluate", { expression: "1" });
      return;
    } catch {
      debuggerAttached = null;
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

// REQ-477: async platform detection — memoized Promise to avoid the SW
// cold-start race. SWs are ephemeral; an automated
// run that fires clear_at during platform-resolve will silently fail to
// select-all if we rely on a sync getPlatformInfo() result that hasn't
// landed yet. Memo the Promise itself, not the resolved value.
let _platformInfoPromise = null;
function _isMac() {
  if (!_platformInfoPromise) {
    _platformInfoPromise = chrome.runtime.getPlatformInfo()
      .then(info => info && info.os === "mac")
      .catch(err => {
        console.warn("[TestRobin] REQ-477 getPlatformInfo failed, defaulting to non-mac:", err);
        return false;
      });
  }
  return _platformInfoPromise;
}

// REQ-477: shared click-at helper with symmetric clickCount on press +
// release. Without symmetry, some sites' synthetic-click detection
// treats the dispatch as a drag start.
async function _clickAt(x, y) {
  await cdpSend("Input.dispatchMouseEvent", {
    type: "mousePressed", x, y, button: "left", clickCount: 1,
  });
  await cdpSend("Input.dispatchMouseEvent", {
    type: "mouseReleased", x, y, button: "left", clickCount: 1,
  });
}

// REQ-477: SPECIAL_KEYS dictionary. Expanded from the original 4 keys
// (Enter/Tab/Backspace/Escape) to include
// Delete/Home/End/PageUp/PageDown/Insert + 4 arrow keys.
// Format: { key, code, windowsVirtualKeyCode?, commands? }
const SPECIAL_KEYS = {
  Enter:      { key: "Enter",      code: "Enter",      windowsVirtualKeyCode: 13 },
  Tab:        { key: "Tab",        code: "Tab",        windowsVirtualKeyCode: 9  },
  Backspace:  { key: "Backspace",  code: "Backspace",  windowsVirtualKeyCode: 8  },
  Escape:     { key: "Escape",     code: "Escape",     windowsVirtualKeyCode: 27 },
  Delete:     { key: "Delete",     code: "Delete",     windowsVirtualKeyCode: 46 },
  Home:       { key: "Home",       code: "Home",       windowsVirtualKeyCode: 36 },
  End:        { key: "End",        code: "End",        windowsVirtualKeyCode: 35 },
  PageUp:     { key: "PageUp",     code: "PageUp",     windowsVirtualKeyCode: 33 },
  PageDown:   { key: "PageDown",   code: "PageDown",   windowsVirtualKeyCode: 34 },
  Insert:     { key: "Insert",     code: "Insert",     windowsVirtualKeyCode: 45 },
  ArrowUp:    { key: "ArrowUp",    code: "ArrowUp",    windowsVirtualKeyCode: 38 },
  ArrowDown:  { key: "ArrowDown",  code: "ArrowDown",  windowsVirtualKeyCode: 40 },
  ArrowLeft:  { key: "ArrowLeft",  code: "ArrowLeft",  windowsVirtualKeyCode: 37 },
  ArrowRight: { key: "ArrowRight", code: "ArrowRight", windowsVirtualKeyCode: 39 },
};

// REQ-477: strict whitespace handling. Decided 2026-05-28 — fail-loud
// rather than silently typing "Enter " as a 6-character string when the
// LLM hallucinates trailing whitespace. Throws ActionFailedError so the
// orchestrator's correction-turn machinery (REQ-464) can recover. Returns
// the special-key descriptor if matched, null if the value is a normal
// printable string.
function _resolveSpecialKey(value) {
  if (typeof value !== "string" || value.length === 0) return null;
  const trimmed = value.trim();
  if (trimmed in SPECIAL_KEYS) {
    if (trimmed !== value) {
      // Near-miss: "Enter " (trailing space) or "\tTab" — fail loudly.
      // Silent garbage typing is worse than a loud retry.
      const err = new Error(
        `REQ-477 special-key '${trimmed}' had whitespace noise (got ` +
        `${JSON.stringify(value)}). Re-emit without whitespace.`
      );
      err.code = "ActionFailedError";
      throw err;
    }
    return SPECIAL_KEYS[trimmed];
  }
  return null;
}

// REQ-471: Input.insertText for printable text — atomic Unicode insertion,
// handles emoji + surrogate pairs natively without per-char synthesis.
// Trade-off: bypasses keydown/keyup events, so will not satisfy strict
// validators (e.g., phone-number masks built around keypress handlers).
// Accepted trade-off; the keydown-driven path is reserved
// for SPECIAL_KEYS (Enter/Tab/etc.) which need physical key semantics.
async function _dispatchText(text) {
  if (!text) return;
  await cdpSend("Input.insertText", { text });
}

// REQ-477: Cmd+A select-all via full modifier chord (vs single synthetic
// event with `modifiers: 4`), the industry standard
// (Puppeteer uses rawKeyDown + commands array). The chord is:
//   modifier down → rawKeyDown 'A' with commands=['selectAll'] → A up →
//   modifier up.
// `commands` is stripped on the keyUp event — Chrome only consumes it on
// keyDown, and leaving it on keyUp can re-fire the editor command on some
// platforms.
async function _selectAllChord() {
  const isMac = await _isMac();
  const modifier = isMac ? 4 : 2;  // 4 = Meta (Cmd), 2 = Control
  const modKey = isMac ? "Meta" : "Control";
  const modCode = isMac ? "MetaLeft" : "ControlLeft";

  // Modifier down
  await cdpSend("Input.dispatchKeyEvent", {
    type: "rawKeyDown", key: modKey, code: modCode, modifiers: modifier,
  });
  // 'A' down with selectAll command — rawKeyDown so Chrome doesn't
  // synthesize a duplicate char event.
  await cdpSend("Input.dispatchKeyEvent", {
    type: "rawKeyDown", key: "a", code: "KeyA",
    modifiers: modifier, commands: ["selectAll"],
  });
  // 'A' up — no commands (Chrome only consumes on keyDown)
  await cdpSend("Input.dispatchKeyEvent", {
    type: "keyUp", key: "a", code: "KeyA", modifiers: modifier,
  });
  // Modifier up
  await cdpSend("Input.dispatchKeyEvent", {
    type: "keyUp", key: modKey, code: modCode,
  });
}

async function handleInputAction(msg) {
  if (!testTabId) throw new Error("REQ-062: no test tab (run not started?)");
  await ensureDebugger(testTabId);

  const x = msg.x, y = msg.y;

  if (msg.type === "click_at") {
    await _clickAt(x, y);
    return { status: "done", action_type: "click", x, y, note: "CDP mouse click" };
  }

  if (msg.type === "type_at") {
    if (x > 0 || y > 0) {
      await _clickAt(x, y);
      await new Promise(r => setTimeout(r, 200));
    }
    const value = msg.value || "";
    // REQ-477: route to special-key dispatch if value resolves to one;
    // throws on whitespace-noise near-miss.
    const special = _resolveSpecialKey(value);
    if (special) {
      await cdpSend("Input.dispatchKeyEvent", {
        type: "rawKeyDown", ...special,
      });
      await cdpSend("Input.dispatchKeyEvent", {
        type: "keyUp", key: special.key, code: special.code,
      });
      return { status: "done", action_type: "type", value, note: "CDP special key" };
    }
    // REQ-471: regular printable text via Input.insertText (atomic Unicode).
    await _dispatchText(value);
    return { status: "done", action_type: "type", value, note: "CDP insertText" };
  }

  if (msg.type === "clear_at") {
    await _clickAt(x, y);
    await new Promise(r => setTimeout(r, 100));
    // REQ-477: Cmd+A on macOS, Ctrl+A elsewhere — full modifier chord.
    await _selectAllChord();
    // Then Delete (Delete > Backspace — Backspace can
    // trigger 'go back' on some pages with empty selection edge cases).
    await cdpSend("Input.dispatchKeyEvent", {
      type: "rawKeyDown", ...SPECIAL_KEYS.Delete,
    });
    await cdpSend("Input.dispatchKeyEvent", {
      type: "keyUp", key: "Delete", code: "Delete",
    });
    return { status: "done", action_type: "clear",
             note: (await _isMac()) ? "CDP Cmd+A + Delete" : "CDP Ctrl+A + Delete" };
  }

  if (msg.type === "select_at") {
    // select_at handles <select> dropdown clicks — keyboard modifiers
    // would be wrong here. Just click.
    await _clickAt(x, y);
    return { status: "done", action_type: "select", note: "CDP click (select needs vision for option location)" };
  }
}

// REQ-062: cleanup on tab close. If the test tab is closed mid-run
// (e.g., user closes the window manually), clear IDs and let the
// backend know via run_aborted so it doesn't hang waiting for actions.
chrome.tabs.onRemoved.addListener((tabId) => {
  if (debuggerAttached === tabId) {
    debuggerAttached = null;
  }
  if (testTabId === tabId) {
    console.log("[TestRobin] REQ-062: test tab", tabId, "closed mid-run");
    testTabId = null;
    testWindowId = null;
    sendToBackend({ type: "run_aborted", reason: "test_tab_closed" });
  }
});

// REQ-062: same handler at window level. If the user closes the entire
// run-window (more common than just closing the tab), abort cleanly.
chrome.windows.onRemoved.addListener((windowId) => {
  if (testWindowId === windowId) {
    console.log("[TestRobin] REQ-062: test window", windowId, "closed mid-run");
    testTabId = null;
    testWindowId = null;
    sendToBackend({ type: "run_aborted", reason: "test_window_closed" });
  }
});

function updateStatusDot(color) {
  const size = 32;
  const dotRadius = 6;
  const canvas = new OffscreenCanvas(size, size);
  const ctx = canvas.getContext("2d");

  fetch(chrome.runtime.getURL("icons/icon32.png"))
    .then(r => r.blob())
    .then(blob => createImageBitmap(blob))
    .then(img => {
      ctx.drawImage(img, 0, 0, size, size);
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
  chrome.action.setBadgeText({ text: "" });
}

// Start disconnected
updateStatusDot("#F44336");
