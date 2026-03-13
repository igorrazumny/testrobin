/**
 * TestRobin HITL Overlay
 *
 * Injected into the target page. Shows execution progress and provides
 * Confirm/Skip/Take Over controls for human-in-the-loop review.
 */

(function () {
  if (document.getElementById("testrobin-overlay")) return;

  // --- Overlay Container ---
  const overlay = document.createElement("div");
  overlay.id = "testrobin-overlay";
  overlay.innerHTML = `
    <div id="tr-header">
      <span id="tr-title">TestRobin</span>
      <span id="tr-status">Idle</span>
      <button id="tr-minimize" title="Minimize">_</button>
    </div>
    <div id="tr-body">
      <div id="tr-speed-control">
        <label id="tr-speed-label">Speed:</label>
        <button class="tr-speed-btn" data-speed="fast">Fast</button>
        <button class="tr-speed-btn" data-speed="normal">Normal</button>
        <button class="tr-speed-btn active" data-speed="slow">Slow</button>
      </div>
      <div id="tr-step-info">
        <div id="tr-step-label">No active run</div>
        <div id="tr-step-desc"></div>
      </div>
      <div id="tr-actions" style="display:none">
        <button id="tr-confirm" class="tr-btn tr-btn-confirm">Confirm</button>
        <button id="tr-skip" class="tr-btn tr-btn-skip">Skip</button>
        <button id="tr-takeover" class="tr-btn tr-btn-takeover">Take Over</button>
      </div>
      <div id="tr-progress">
        <div id="tr-progress-bar"></div>
      </div>
      <div id="tr-step-list"></div>
    </div>
  `;

  // --- Styles (scoped via #testrobin-overlay) ---
  const style = document.createElement("style");
  style.textContent = `
    #testrobin-overlay { position:fixed; top:10px; right:10px; width:320px; background:#1a1a2e; color:#e0e0e0; border-radius:8px; box-shadow:0 4px 20px rgba(0,0,0,0.4); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; font-size:13px; z-index:2147483647; overflow:hidden; }
    #testrobin-overlay.tr-minimized #tr-body { display:none; }
    #testrobin-overlay.tr-minimized { width:160px; }
    #tr-header { display:flex; align-items:center; padding:8px 12px; background:#16213e; cursor:move; user-select:none; }
    #tr-title { font-weight:600; font-size:14px; color:#4cc9f0; flex:1; }
    #tr-status { font-size:11px; padding:2px 8px; border-radius:10px; background:#333; margin-right:8px; }
    #tr-status.running, #tr-status.passed { background:#0f5132; color:#75b798; }
    #tr-status.failed { background:#842029; color:#ea868f; }
    #tr-status.waiting { background:#664d03; color:#ffda6a; }
    #tr-minimize { background:none; border:none; color:#999; cursor:pointer; font-size:16px; padding:0 4px; }
    #tr-body { padding:10px 12px; }
    #tr-step-label { font-weight:600; margin-bottom:4px; }
    #tr-step-desc { color:#aaa; margin-bottom:8px; font-size:12px; }
    #tr-actions { display:flex; gap:6px; margin-bottom:8px; }
    .tr-btn { flex:1; padding:6px 0; border:none; border-radius:4px; font-size:12px; font-weight:600; cursor:pointer; }
    .tr-btn:hover { opacity:0.85; }
    .tr-btn-confirm { background:#198754; color:white; }
    .tr-btn-skip { background:#6c757d; color:white; }
    .tr-btn-takeover { background:#dc3545; color:white; }
    #tr-progress { height:3px; background:#333; border-radius:2px; margin-bottom:8px; overflow:hidden; }
    #tr-progress-bar { height:100%; width:0%; background:#4cc9f0; transition:width 0.3s ease; }
    #tr-step-list { max-height:200px; overflow-y:auto; }
    .tr-step-item { display:flex; align-items:center; padding:3px 0; font-size:12px; border-bottom:1px solid #2a2a3e; }
    .tr-step-item:last-child { border-bottom:none; }
    .tr-step-num { width:24px; text-align:center; color:#888; flex-shrink:0; }
    .tr-step-text { flex:1; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .tr-step-badge { width:18px; text-align:center; flex-shrink:0; font-size:11px; }
    .tr-step-badge.passed { color:#75b798; }
    .tr-step-badge.failed { color:#ea868f; }
    .tr-step-badge.running { color:#ffda6a; }
    .tr-step-badge.skipped { color:#888; }
    .tr-step-badge.pending { color:#555; }
    #tr-speed-control { display:flex; align-items:center; gap:4px; margin-bottom:8px; padding-bottom:8px; border-bottom:1px solid #2a2a3e; }
    #tr-speed-label { font-size:11px; color:#888; margin-right:4px; }
    .tr-speed-btn { background:#2a2a3e; border:1px solid #444; color:#aaa; border-radius:4px; padding:3px 10px; font-size:11px; cursor:pointer; transition:all 0.2s; }
    .tr-speed-btn:hover { border-color:#4cc9f0; color:#e0e0e0; }
    .tr-speed-btn.active { background:#4cc9f0; color:#1a1a2e; border-color:#4cc9f0; font-weight:600; }
  `;

  document.head.appendChild(style);
  document.body.appendChild(overlay);

  // --- Drag ---
  let isDragging = false;
  let dragX = 0, dragY = 0;
  const header = overlay.querySelector("#tr-header");
  header.addEventListener("mousedown", (e) => {
    isDragging = true;
    dragX = e.clientX - overlay.offsetLeft;
    dragY = e.clientY - overlay.offsetTop;
  });
  document.addEventListener("mousemove", (e) => {
    if (!isDragging) return;
    overlay.style.left = (e.clientX - dragX) + "px";
    overlay.style.top = (e.clientY - dragY) + "px";
    overlay.style.right = "auto";
  });
  document.addEventListener("mouseup", () => { isDragging = false; });

  // --- Minimize ---
  overlay.querySelector("#tr-minimize").addEventListener("click", () => {
    overlay.classList.toggle("tr-minimized");
  });

  // --- Speed control ---
  const SPEED_SETTINGS = {
    fast: { highlight: 0, afterAction: 100, label: "Regression" },
    normal: { highlight: 800, afterAction: 400, label: "Normal" },
    slow: { highlight: 2000, afterAction: 1000, label: "Demo" },
  };
  let currentSpeed = "slow";

  overlay.querySelectorAll(".tr-speed-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      overlay.querySelectorAll(".tr-speed-btn").forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      currentSpeed = btn.dataset.speed;
    });
  });

  // --- State ---
  let currentRun = null;
  let pendingResolve = null;

  // --- HITL buttons ---
  overlay.querySelector("#tr-confirm").addEventListener("click", () => {
    if (pendingResolve) { pendingResolve("confirm"); pendingResolve = null; }
    hideActions();
  });
  overlay.querySelector("#tr-skip").addEventListener("click", () => {
    if (pendingResolve) { pendingResolve("skip"); pendingResolve = null; }
    hideActions();
  });
  overlay.querySelector("#tr-takeover").addEventListener("click", () => {
    if (pendingResolve) { pendingResolve("take_over"); pendingResolve = null; }
    hideActions();
  });

  function hideActions() {
    overlay.querySelector("#tr-actions").style.display = "none";
  }

  // --- Public API (called from content script message handler) ---
  window.__testrobin = {
    startRun(steps) {
      currentRun = { steps, results: [] };
      renderSteps(steps);
      setStatus("running", "Running");
      overlay.classList.remove("tr-minimized");
    },

    updateStep(stepNum, status, desc) {
      const label = overlay.querySelector("#tr-step-label");
      const descEl = overlay.querySelector("#tr-step-desc");
      label.textContent = `Step ${stepNum} of ${currentRun ? currentRun.steps.length : "?"}`;
      descEl.textContent = desc || "";
      updateStepBadge(stepNum, status);
      updateProgress();
      if (status === "running") {
        setStatus("running", `Step ${stepNum}`);
      }
    },

    completeStep(stepNum, status) {
      updateStepBadge(stepNum, status);
      updateProgress();
    },

    requestConfirmation(stepNum, desc) {
      const label = overlay.querySelector("#tr-step-label");
      label.textContent = `Confirm step ${stepNum}?`;
      overlay.querySelector("#tr-step-desc").textContent = desc || "";
      overlay.querySelector("#tr-actions").style.display = "flex";
      setStatus("waiting", "Waiting");
      return new Promise((resolve) => { pendingResolve = resolve; });
    },

    stepStatus(stepNum, message) {
      const descEl = overlay.querySelector("#tr-step-desc");
      descEl.textContent = message || "";
      setStatus("waiting", `Step ${stepNum} — waiting`);
    },

    getSpeed() {
      return SPEED_SETTINGS[currentSpeed] || SPEED_SETTINGS.normal;
    },

    finishRun(summary) {
      const passed = summary.passed || 0;
      const total = summary.total || 0;
      const failed = summary.failed || 0;
      if (failed > 0) {
        setStatus("failed", `${passed}/${total} passed`);
      } else {
        setStatus("passed", `${passed}/${total} passed`);
      }
      overlay.querySelector("#tr-step-label").textContent = "Run complete";
      overlay.querySelector("#tr-step-desc").textContent = "";
      hideActions();
    },
  };

  // --- Rendering helpers ---
  function setStatus(cls, text) {
    const el = overlay.querySelector("#tr-status");
    el.className = cls;
    el.textContent = text;
  }

  function renderSteps(steps) {
    const list = overlay.querySelector("#tr-step-list");
    list.innerHTML = "";
    steps.forEach((s) => {
      const item = document.createElement("div");
      item.className = "tr-step-item";
      item.dataset.step = s.step_number;
      const truncated = (s.intent || s.description || "").substring(0, 50);
      item.innerHTML = `
        <span class="tr-step-num">${s.step_number}</span>
        <span class="tr-step-text">${escapeHtml(truncated)}</span>
        <span class="tr-step-badge pending" data-badge="${s.step_number}">-</span>
      `;
      list.appendChild(item);
    });
  }

  function updateStepBadge(stepNum, status) {
    const badge = overlay.querySelector(`[data-badge="${stepNum}"]`);
    if (!badge) return;
    badge.className = `tr-step-badge ${status}`;
    const icons = { passed: "P", failed: "F", running: "...", skipped: "S", pending: "-" };
    badge.textContent = icons[status] || "?";
  }

  function updateProgress() {
    if (!currentRun) return;
    const done = overlay.querySelectorAll(
      '.tr-step-badge.passed, .tr-step-badge.failed, .tr-step-badge.skipped'
    ).length;
    const pct = (done / currentRun.steps.length) * 100;
    overlay.querySelector("#tr-progress-bar").style.width = pct + "%";
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text;
    return div.innerHTML;
  }
})();
