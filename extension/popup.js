/**
 * TestRobin Extension Popup
 */

const statusBar = document.getElementById("statusBar");
const connectBtn = document.getElementById("connectBtn");
const readDomBtn = document.getElementById("readDomBtn");
const info = document.getElementById("info");
const sessionInfo = document.getElementById("sessionInfo");
const sessionIdEl = document.getElementById("sessionId");
const copySessionBtn = document.getElementById("copySessionBtn");
const copyFeedback = document.getElementById("copyFeedback");

copySessionBtn.addEventListener("click", () => {
  const id = sessionIdEl.textContent;
  if (id) {
    navigator.clipboard.writeText(id);
    copyFeedback.style.display = "inline";
    setTimeout(() => { window.close(); }, 400);
  }
});

// Show current target tab info (but don't change it)
chrome.runtime.sendMessage({ type: "get_status" }, (resp) => {
  if (resp && resp.connected) {
    setConnected(true);
  }
  if (resp && resp.sessionId) {
    sessionIdEl.textContent = resp.sessionId;
    sessionInfo.style.display = "block";
  }
  // Show which tab is the current target
  if (resp && resp.activeTabId) {
    chrome.tabs.get(resp.activeTabId, (tab) => {
      if (tab) {
        info.textContent = "Target: " + (tab.url || tab.title);
      }
    });
  }
});

connectBtn.addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "get_status" }, (resp) => {
    if (resp && resp.connected) {
      chrome.runtime.sendMessage({ type: "disconnect" });
      setConnected(false);
    } else {
      // Set the current tab as target ONLY when connecting
      chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
        if (tabs[0]) {
          chrome.runtime.sendMessage({ type: "set_active_tab", tabId: tabs[0].id });
          info.textContent = "Target: " + (tabs[0].url || tabs[0].title);
        }
        chrome.runtime.sendMessage({ type: "connect" });
        setConnected(true);
        // Re-check actual status after WebSocket has time to open
        setTimeout(() => {
          chrome.runtime.sendMessage({ type: "get_status" }, (s) => {
            if (s) setConnected(s.connected);
          });
        }, 2000);
      });
    }
  });
});

readDomBtn.addEventListener("click", () => {
  chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
    if (!tabs[0]) return;
    chrome.tabs.sendMessage(tabs[0].id, { type: "read_dom" }, (resp) => {
      if (resp && resp.data) {
        info.textContent = `Found ${resp.data.elementCount} interactive elements on ${resp.data.url}`;
      } else {
        info.textContent = "No response from content script";
      }
    });
  });
});

function setConnected(connected) {
  if (connected) {
    statusBar.className = "status connected";
    statusBar.textContent = "Connected";
    connectBtn.textContent = "Disconnect";
    connectBtn.className = "danger";
  } else {
    statusBar.className = "status disconnected";
    statusBar.textContent = "Disconnected";
    connectBtn.textContent = "Connect to Backend";
    connectBtn.className = "primary";
  }
}
