/**
 * TestRobin Extension Popup
 */

const statusBar = document.getElementById("statusBar");
const connectBtn = document.getElementById("connectBtn");
const readDomBtn = document.getElementById("readDomBtn");
const info = document.getElementById("info");

// Check current status
chrome.runtime.sendMessage({ type: "get_status" }, (resp) => {
  if (resp && resp.connected) {
    setConnected(true);
  }
});

connectBtn.addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "get_status" }, (resp) => {
    if (resp && resp.connected) {
      chrome.runtime.sendMessage({ type: "disconnect" });
      setConnected(false);
    } else {
      chrome.runtime.sendMessage({ type: "connect" });
      setConnected(true);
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
