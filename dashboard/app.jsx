const { useState, useCallback, useRef, useEffect } = React;

const API_BASE = window.location.origin;

// REQ-516 — File System Access API (showSaveFilePicker / showOpenFilePicker)
// is blocked from cross-origin iframes with the runtime error
// "Cross origin sub frames aren't allowed to show a file picker". The dashboard
// is consumed two ways: as a normal tab where the API works, and embedded in a
// Google Sites iframe where it does not. Detect iframe context once at load and
// route Save / Import through the legacy blob-download / hidden-input fallback
// when in an iframe. Defensive try/catch — comparing window references should
// never throw, but a future browser tightening shouldn't crash the app.
let IN_IFRAME = false;
try { IN_IFRAME = window.self !== window.top; } catch (e) { IN_IFRAME = true; }

// Error boundary — prevents white screen crashes
class ErrorBoundary extends React.Component {
  constructor(props) { super(props); this.state = { error: null }; }
  static getDerivedStateFromError(error) { return { error }; }
  componentDidCatch(error, info) { console.error("[TestRobin] Render crash:", error, info.componentStack); }
  render() {
    if (this.state.error) {
      return React.createElement("div", { className: "app app-body" },
        React.createElement("div", { className: "card", style: { borderLeft: "3px solid #dc3545" } },
          React.createElement("h2", { style: { color: "#dc3545" } }, "Something went wrong"),
          React.createElement("p", { style: { fontSize: "13px", marginBottom: "12px" } }, String(this.state.error)),
          React.createElement("button", { className: "btn btn-primary", onClick: () => this.setState({ error: null }) }, "Try Again"),
          React.createElement("button", { className: "btn btn-secondary", style: { marginLeft: "8px" },
            onClick: () => window.location.reload() }, "Reload Page")
        )
      );
    }
    return this.props.children;
  }
}

// Randomized placeholder examples — keeps the UI fresh
const REQUIREMENT_EXAMPLES = [
  "1. User can order a mass-produced lightsaber online\n2. Cart must reject Sith-red crystals for Jedi accounts",
  "1. Coffee machine must refuse to brew before 6am\n2. Emergency espresso override requires manager PIN",
  "1. Cat photo upload must reject dogs\n2. AI cuteness score displayed with confidence percentage",
  "1. Pizza builder must enforce max 12 toppings\n2. Pineapple selection triggers confirmation dialog",
  "1. Playlist shuffle must never play Nickelback twice in a row\n2. Volume cannot exceed 11 (Spinal Tap mode)",
  "1. Login must work with password managers\n2. 'Forgot password' flow completes in under 3 clicks",
  "1. Search autocomplete responds within 200ms\n2. Typo tolerance handles up to 2 character swaps",
  "1. Dark mode toggle persists across sessions\n2. System theme detection on first visit",
];
const TEST_CASE_EXAMPLES = [
  "Happy path: order lightsaber with valid crystal\nNegative: Sith crystal rejected for Jedi",
  "Happy path: brew coffee at 7am\nEdge case: 5:59am blocked, 6:00am allowed",
  "Happy path: upload cat photo scores 95%\nNegative: dog photo rejected with helpful message",
  "Happy path: build pizza with 5 toppings\nBoundary: 12 toppings accepted, 13 rejected",
  "Happy path: shuffle plays varied genres\nNegative: Nickelback back-to-back blocked",
  "Happy path: login with 1Password autofill\nHappy path: reset password in 2 clicks",
  "Happy path: search 'reciepe' finds 'recipe'\nPerformance: autocomplete under 200ms",
  "Happy path: dark mode saved in localStorage\nEdge case: system switches light-to-dark mid-session",
];
function randomPlaceholder(type) {
  const i = Math.floor(Math.random() * REQUIREMENT_EXAMPLES.length);
  if (type === "requirements") return "Enter requirements (one per line)\n\nExample:\n" + REQUIREMENT_EXAMPLES[i];
  if (type === "testcases") return "Existing test case titles (one per line)\n\n" + TEST_CASE_EXAMPLES[i];
  return "";
}

// Auth helper — adds JWT token, throws on 401 (callers check _signingOut to suppress error UI)
let _signingOut = false;
// REQ-594 clause 5: the dashboard's automatic refreshes mark themselves, so they never keep TestRobin awake
const BACKGROUND = { headers: { "X-TestRobin-Background": "1" } };

function authFetch(url, opts = {}) {
  const token = localStorage.getItem("runrobin_token");
  const headers = { ...opts.headers };
  if (token) { headers["Authorization"] = `Bearer ${token}`; }
  return fetch(url, { ...opts, headers }).then(resp => {
    if (resp.status === 401) { handleSignOut(); throw new Error("Session expired"); }
    return resp;
  });
}

// REQ-492: what the dashboard keeps in the browser; signing out removes all of it (no draft survives a login)
function clearBrowserState() {
  try {
    ["runrobin_token", "runrobin_user"].forEach(k => localStorage.removeItem(k));
    Object.keys(localStorage).filter(k => k.startsWith("testrobin.")).forEach(k => localStorage.removeItem(k));
  } catch (_) { /* storage unavailable: nothing kept */ }
}

function handleSignOut() {
  _signingOut = true;
  const demo = isDemo(), token = localStorage.getItem("runrobin_token");  // REQ-612: a demo sign-out ends the sandbox
  if (demo && token) fetch(`${API_BASE}/demo/leave`, { method: "POST", headers: { Authorization: `Bearer ${token}` }, keepalive: true }).catch(() => {});
  clearBrowserState();
  window.location.replace(demo ? "/demo" : "/login.html");
}

// REQ-598: the live demo's visitor (role "demo"): the server refuses its changes; the dashboard hides them.
function isDemo() {
  try { return ((JSON.parse(localStorage.getItem("runrobin_user") || "null") || {}).role === "demo"); } catch (_) { return false; }
}

// REQ-610 clause 4: a saved case's outcome by the evidence report's own rules (backend/report.py outcome), never inferred from an absence of failures
function runOutcome(run) {
  if (!["completed", "aborted", "failed"].includes(run.status)) return "running";
  const words = (run.results || []).map(resultWord);
  if (!words.length || words.includes("Execution error")) return "error";
  if (words.includes("Failed")) return "failed";
  if (run.status === "failed") return "error";
  return words.length === run.total_steps && words.every(w => w === "Passed") ? "passed" : "inconclusive";
}

// REQ-612: a demo visitor's pictures need the visitor's login, which an <img> cannot send; no address is a credential
function RunImage({ src, ...rest }) {
  const demo = isDemo();
  const [shown, setShown] = useState(demo ? null : src);
  useEffect(() => {
    if (!demo) { setShown(src); return; }
    setShown(null);  // never the previous picture under a new step's address
    let url = null, live = true;
    authFetch(src).then(r => r.ok ? r.blob() : null).then(b => { if (b && live) { url = URL.createObjectURL(b); setShown(url); } }).catch(() => {});
    return () => { live = false; if (url) URL.revokeObjectURL(url); };
  }, [src]);
  return shown ? <img src={shown} {...rest} /> : null;
}

function App() {
  const FolderUI = globalThis.FolderPanel, CasePage = globalThis.TestCasePage;
  const [systemsView, setSystemsView] = useState(false);  // REQ-609: the Applications page, as Systems
  const [openCase, setOpenCase] = useState(null);         // REQ-609: { id, title, trail: [suite names] }
  const [treeVersion, setTreeVersion] = useState(0);
  const treeScroll = useRef(0);
  const [caseResults, setCaseResults] = useState({});     // REQ-610 clause 4: runs of saved cases in this visit
  const noteCase = (id, entry) => setCaseResults(r => r[id] && (r[id].order || 0) > entry.order ? r : { ...r, [id]: entry });
  // REQ-610 clause 4: each run of a saved case is followed by itself, bound to its own ids, whatever the page shows
  const followCaseRun = (caseId, id, order) => {
    let misses = 0;
    const tick = async () => {  // one request at a time, so an older answer can never arrive after a newer one
      try {
        const d = await (await authFetch(`${API_BASE}/runs/${id}`, BACKGROUND)).json();  // REQ-594: an automatic follow-up, not use
        if (d.run_id !== id) {  // a run is readable only once its task starts, moments after /runs/start answers
          if (++misses < 120) setTimeout(tick, 1000);
          else noteCase(caseId, { status: "inconclusive", run_id: id, order, reason: "This run's record is no longer available." });
          return;
        }
        const status = runOutcome(d);
        noteCase(caseId, { status, run_id: id, order, started: d.started_at ? d.started_at * 1000 : null, finished: status !== "running" && d.finished_at ? d.finished_at * 1000 : null });
        if (status === "running") setTimeout(tick, 1000);
      } catch (e) { if (!_signingOut) setTimeout(tick, 1000); }
    };
    noteCase(caseId, { status: "running", run_id: id, order, started: null, finished: null });
    tick();
  };
  const [steps, setSteps] = useState(null);
  const [title, setTitle] = useState("");
  const [sourceFile, setSourceFile] = useState("");
  const [editingStep, setEditingStep] = useState(null);
  const [compiling, setCompiling] = useState(false);
  const [error, setError] = useState(null);
  const [busyRetry, setBusyRetry] = useState(null);  // REQ-606 clause 6: the refused start, for the visitor's own Try again
  const [runId, setRunId] = useState(null);
  const [runStatus, setRunStatus] = useState(null);
  const [runHeadless, setRunHeadless] = useState(false); // REQ-585: live view only for headless runs
  const [activeTab, setActiveTab] = useState("script");
  const [appVersion, setAppVersion] = useState("...");
  const [dbMode, setDbMode] = useState(false);
  const [selectedApp, setSelectedApp] = useState(null);
  const [sessionCount, setSessionCount] = useState(0);
  // REQ-492: nothing of TestRobin is drawn before the server has confirmed the login (authOk). The editor starts
  // empty: with a database an application's draft is the server's (REQ-449) and the browser keeps none; only a
  // local run without a database keeps its draft in the browser (REQ-438), read once the gate knows the mode.
  const [authOk, setAuthOk] = useState(false);
  const [scriptText, setScriptText] = useState("");
  const [scriptTitle, setScriptTitle] = useState("");
  const [draftFor, setDraftFor] = useState(null);       // the application whose draft the editor holds
  // the draft as the editor's application loaded it; `edited` once anything other than that has been saved
  const loaded = useRef(null);

  // REQ-449/492: edits are saved to the editor's own application only, once its draft has loaded and the text
  // differs from the server's; without a database (REQ-438) they are kept in the browser instead.
  useEffect(() => {
    if (!authOk) return;
    const t = setTimeout(() => {
      if (!dbMode) {
        try { localStorage.setItem("testrobin.scriptDraft", scriptText || ""); localStorage.setItem("testrobin.scriptTitle", scriptTitle || ""); }
        catch (e) { console.warn("[REQ-442] write draft failed:", e); }
        return;
      }
      const appId = selectedApp?.id;
      if (!appId || draftFor !== appId || isDemo()) return;  // REQ-598: the demo's drafts are the server's, read-only
      const l = loaded.current;
      if (!l || l.app !== appId) return;
      // opening an application writes nothing; from the first edit on, every value the editor settles on is saved
      // (an undo back to the loaded text included), each on its own, whatever happened to an earlier save
      if (!l.edited && scriptText === l.text && scriptTitle === l.title) return;
      l.edited = true;
      authFetch(`${API_BASE}/applications/${appId}/draft`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ script: scriptText || "", title: scriptTitle || "" }),
      }).catch((e) => console.warn("[REQ-449] PUT draft failed:", e));
    }, 500);
    return () => clearTimeout(t);
  }, [scriptText, scriptTitle, selectedApp?.id, draftFor, authOk, dbMode]);

  // REQ-449/492: switching to an application shows that application's own draft, or an empty editor
  useEffect(() => {
    setDraftFor(null);
    if (!selectedApp?.id) return;
    const appId = selectedApp.id;
    setScriptText(""); setScriptTitle("");
    loaded.current = null;
    let cancelled = false;
    // only a valid answer is a draft (an empty one included); a failed or malformed answer leaves the editor unsaved,
    // so it can never replace a draft the server still holds
    authFetch(`${API_BASE}/applications/${appId}/draft`)
      .then(r => r.ok ? r.json() : Promise.reject(new Error(`draft ${r.status}`)))
      .then(d => {
        if (cancelled) return;
        if (!d || typeof d.script !== "string" || typeof d.title !== "string") throw new Error("draft answer without script and title");
        loaded.current = { app: appId, text: d.script, title: d.title, edited: false };
        setScriptText(d.script); setScriptTitle(d.title); setDraftFor(appId);
      })
      .catch((e) => { if (!cancelled) console.warn("[REQ-449] GET draft failed; edits stay unsaved rather than overwrite it:", e); });
    return () => { cancelled = true; };
  }, [selectedApp?.id]);

  // REQ-442 diag: log when handleReset clears the script — most likely
  // cause of "doesn't survive refresh" is something triggering a reset
  // we don't expect.
  useEffect(() => {
    if (scriptText === "") {
      console.log("[REQ-442] scriptText became EMPTY at",
                  new Date().toISOString(), "— stack:", new Error("trace").stack);
    }
  }, [scriptText]);

  // REQ-492: the gate. Version and mode from /health; with a database, the login must be confirmed by the server
  // (GET /auth/me) before anything is drawn; no login or a refused one goes to sign-in without any content.
  useEffect(() => {
    // only a valid /health answer that states the mode opens anything; an error or an unknown answer keeps the gate shut
    fetch(`${API_BASE}/health`)
      .then(r => r.ok ? r.json() : Promise.reject(new Error(`health ${r.status}`)))
      .then(d => {
        if (!d || typeof d.db_mode !== "boolean") throw new Error("health answer without its mode");
        setAppVersion(d.version || "unknown");
        setDbMode(d.db_mode);
        if (d.db_mode === false) {  // a local run without a database has no logins; its draft is kept in this browser
          try { setScriptText(localStorage.getItem("testrobin.scriptDraft") || ""); setScriptTitle(localStorage.getItem("testrobin.scriptTitle") || ""); } catch (_) { /* none */ }
          setAuthOk(true);
          return;
        }
        if (!localStorage.getItem("runrobin_token")) { handleSignOut(); return; }
        return authFetch(`${API_BASE}/auth/me`).then(r => r.ok ? r.json() : Promise.reject(new Error(`login check ${r.status}`)))
          .then(me => {
            if (!me || !me.user || !me.user.id) throw new Error("login check without a user");
            localStorage.setItem("runrobin_user", JSON.stringify(me.user));  // the role as the server sees it
            ["testrobin.scriptDraft", "testrobin.scriptTitle"].forEach(k => localStorage.removeItem(k));  // drafts of older versions
            setAuthOk(true);
          });
      })
      .catch((e) => {  // a refused login is already on its way to sign-in; anything else: say the server cannot be reached
        if (e && e.message === "Session expired") return;
        console.warn("[REQ-492] the login could not be confirmed:", e); setAppVersion("offline");
      });
  }, []);

  // Poll session count for header indicator
  useEffect(() => {
    const check = () => {
      authFetch(`${API_BASE}/sessions`, BACKGROUND).then(r => r.json())
        .then(d => setSessionCount((d.sessions || []).length))
        .catch(() => setSessionCount(0));
    };
    check();
    const iv = setInterval(check, 5000);
    return () => clearInterval(iv);
  }, []);

  const handleCompile = useCallback(async () => {
    console.log("[TestRobin] Compile clicked, steps:", steps?.length);
    if (!steps) { console.warn("[TestRobin] No steps to compile"); return; }
    setCompiling(true);
    setError(null);
    const url = `${API_BASE}/test-cases/compile-steps`;
    const body = JSON.stringify({ steps, app_id: selectedApp?.id || "", title });
    console.log("[TestRobin] POST", url, "body size:", body.length);
    try {
      const resp = await authFetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
      });
      console.log("[TestRobin] Compile response:", resp.status, resp.statusText);
      const data = await resp.json();
      console.log("[TestRobin] Compile data:", JSON.stringify(data).slice(0, 200));
      if (data.error) { setError(data.error); return; }
      setSteps(data.steps || []);
    } catch (e) {
      if (!_signingOut) { console.error("[TestRobin] Compile error:", e); setError(`Compile failed: ${e.message}`); }
    } finally {
      setCompiling(false);
    }
  }, [steps, selectedApp, title]);

  const updateStep = useCallback((index, field, value) => {
    setSteps((prev) => {
      const updated = [...prev];
      updated[index] = { ...updated[index], [field]: value };
      return updated;
    });
  }, []);

  const handleReset = useCallback(() => {
    setSteps(null);
    setTitle("");
    setSourceFile("");
    setError(null);
    setBusyRetry(null);
    setEditingStep(null);
    setRunId(null);
    setRunStatus(null);
    setScriptText("");
    setScriptTitle("");
  }, []);

  const handleAcceptGenerated = useCallback((tcTitle, tcSteps) => {
    setTitle(tcTitle);
    setSourceFile("script");
    setSteps(tcSteps);
  }, []);

  const handleScriptExecute = useCallback(async (tcTitle, tcSteps, sessionId, rawScript, headless, link) => {
    setTitle(tcTitle);
    setSourceFile(link?.label || "script");
    setSteps(tcSteps);
    setActiveTab("execution");
    setError(null);
    setBusyRetry(null);
    setRunId(null);
    setRunStatus(null);
    setRunHeadless(!!headless);  // REQ-585: drive the live side-by-side view
    try {
      const resp = await authFetch(`${API_BASE}/runs/start`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId, steps: tcSteps, app_id: link?.app_id ?? (selectedApp?.id || ""), test_case_id: link?.test_case_id || "", title: tcTitle, script_text: rawScript || "", headless: !!headless }),
      });
      const data = await resp.json();
      if (data.error && !data.busy && link?.test_case_id) noteCase(link.test_case_id, { status: "not_run", order: link.attempt, reason: data.error });
      if (data.busy) { setBusyRetry([tcTitle, tcSteps, sessionId, rawScript, headless, link]); setRunHeadless(false); return; }
      if (data.error) { setError(data.error); setRunHeadless(false); return; }
      if (link?.test_case_id) followCaseRun(link.test_case_id, data.run_id, link.attempt);
      setRunId(data.run_id);
    } catch (e) {
      setRunHeadless(false);  // REQ-585: don't leave the live view armed on a failed start
      if (!_signingOut) setError(`Execute failed: ${e.message}`);
    }
  }, [selectedApp]);

  const handleBackToEditor = useCallback(() => {
    setSteps(null);
    setRunId(null);
    setRunStatus(null);
    setRunHeadless(false);
    setError(null);
    setBusyRetry(null);
    setCompiling(false);
    setActiveTab("script");
  }, []);

  const handleExecute = useCallback(async (sessionId) => {
    if (!steps || !sessionId) return;
    setError(null);
    setRunStatus(null);
    setRunHeadless(false);  // REQ-585: the extension path is never headless
    try {
      const resp = await authFetch(`${API_BASE}/runs/start`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId, steps, app_id: selectedApp?.id || "", title }),
      });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      setRunId(data.run_id);
    } catch (e) {
      if (!_signingOut) setError(`Execute failed: ${e.message}`);
    }
  }, [steps]);

  // REQ-040: subscribe to run state via SSE; fall back to polling on failure.
  // REQ-039 (the 500ms poll) remains as the fallback path so connectivity
  // hiccups, blocked EventSource, or missing browser support degrade
  // gracefully to the same UX the dashboard had yesterday.
  useEffect(() => {
    if (!runId) return;

    let pollHandle = null;
    let es = null;
    let settled = false;  // REQ-612: polls overlap, so an older answer can land after the final one; nothing moves a finished run back

    const onSnapshot = (data) => {
      if (settled || !data || data.error) return;
      settled = ["completed", "aborted", "failed"].includes(data.status);
      setRunStatus(data);
    };

    const startPolling = () => {
      if (pollHandle) return;
      pollHandle = setInterval(async () => {
        try {
          const resp = await authFetch(`${API_BASE}/runs/${runId}`, BACKGROUND);
          const data = await resp.json();
          if (data.error) return;
          onSnapshot(data);
          if (data.status === "completed" || data.status === "aborted" || data.status === "failed") {  // REQ-485
            clearInterval(pollHandle);
            pollHandle = null;
          }
        } catch (e) { /* ignore polling errors */ }
      }, 500);
    };

    if (typeof EventSource !== "undefined" && !isDemo()) {  // REQ-612: a stream cannot send the visitor's login; the demo polls
      try {
        es = new EventSource(`${API_BASE}/runs/${runId}/stream`);
        es.onmessage = (event) => {
          try {
            const data = JSON.parse(event.data);
            onSnapshot(data);
            if (data.status === "completed" || data.status === "aborted" || data.status === "failed") {  // REQ-485
              es.close();
              es = null;
            }
          } catch (e) { /* malformed payload, ignore */ }
        };
        es.onerror = () => {
          // SSE failed (server 5xx, blocked, network drop) — fall back.
          if (es) { es.close(); es = null; }
          startPolling();
        };
      } catch (e) {
        startPolling();
      }
    } else {
      startPolling();
    }

    return () => {
      settled = true;
      if (es) es.close();
      if (pollHandle) clearInterval(pollHandle);
    };
  }, [runId]);

  // REQ-609: the tree stays mounted behind the other pages, so coming back finds it as it was left, scroll included
  const onTree = dbMode && !selectedApp && !openCase && !systemsView;
  const scroller = () => document.body.classList.contains("embed") ? document.querySelector(".app") : document.scrollingElement;
  useEffect(() => { if (onTree && scroller()) scroller().scrollTop = treeScroll.current; }, [onTree]);
  const leaveTree = () => { if (onTree && scroller()) treeScroll.current = scroller().scrollTop; };
  const goHome = () => { setSelectedApp(null); setOpenCase(null); setSystemsView(false); handleReset(); setTreeVersion(v => v + 1); };  // a draft run under Systems can add a test case
  const path = !dbMode || onTree ? null : openCase
    ? [...openCase.trail.map(name => [name, goHome]), [openCase.title]]
    : selectedApp ? [["Systems", () => { setSelectedApp(null); handleReset(); }], [selectedApp.name]] : [["Systems"]];

  if (!authOk) {  // REQ-492: a neutral loading state, nothing of TestRobin's content
    return (
      <div className="app" style={{ textAlign: "center", paddingTop: "120px", color: "#888" }}>
        <img src="assets/logo.png" alt="TestRobin" style={{ height: "54px" }} />
        <div style={{ marginTop: "16px", fontSize: "14px" }}>
          {appVersion === "offline" ? "TestRobin cannot be reached right now. Reload the page to try again." : "Checking your sign-in..."}
        </div>
      </div>
    );
  }

  return (
    <div className="app">
      {/* REQ-610: the shared header */}
      <header className="tr-header"><div className="tr-inner">
        <a className="brand topbar-logo" href="/" onClick={(e) => { e.preventDefault(); goHome(); }}>
          <img src="assets/icon-32.png" alt="" height="28" />
          <span>TestRobin</span>
        </a>
        {isDemo() && <span className="env-chip" title="A shared, read-only demo account: run its pre-filled tests, at most 3 an hour."><span className="env-dot" />Live demo</span>}
        <span className="header-spacer" />
        <span className="session-state" title={sessionCount > 0 ? `${sessionCount} browser(s) connected` : "No browser connected"}>
          <span className={sessionCount > 0 ? "session-dot on" : "session-dot"} />{sessionCount > 0 ? "Session active" : "No active session"}
        </span>
        {dbMode && <button className="btn-outline" onClick={handleSignOut}>Sign out</button>}
      </div></header>
      <div className={onTree ? "app-body on-tree" : "app-body"}>

      {error && (
        <div className="card" style={{ borderLeft: "3px solid #dc3545" }}>
          <p style={{ color: "#dc3545" }}>{error}</p>
        </div>
      )}
      {busyRetry && <globalThis.BusyNotice onRetry={() => handleScriptExecute(...busyRetry)} />}

      {path && <nav className="path" aria-label="Path"><button className="link-action" onClick={goHome}>Test suites</button>
        {path.map(([name, go], i) => <span key={i}> / {go ? <button className="link-action" onClick={go}>{name}</button> : <span>{name}</span>}</span>)}</nav>}
      {dbMode && <div hidden={!onTree}><FolderUI request={authFetch} report={fetchReport} demo={isDemo()} version={treeVersion} caseResults={caseResults}
        onRunCase={(tc, trail, own) => { leaveTree(); handleReset(); setOpenCase({ id: tc.id, title: tc.title, trail, autoRun: { own } }); setActiveTab("script"); }}
        onSystems={() => { leaveTree(); setSystemsView(true); }}
        onOpenCase={(tc, trail) => { leaveTree(); handleReset(); setOpenCase({ id: tc.id, title: tc.title, trail }); setActiveTab("script"); }} /></div>}
      {!dbMode || selectedApp ? (
        <>
          {selectedApp && !steps && <AppDocuments appId={selectedApp.id} />}
          <div className="tab-bar">
            <button className={`tab-btn ${activeTab === "script" ? "active" : ""}`}
              onClick={() => setActiveTab("script")}>Script Editor</button>
            {!isDemo() && <button className={`tab-btn ${activeTab === "generate" ? "active" : ""}`}
              onClick={() => setActiveTab("generate")}>Generate from Requirements</button>}
            {selectedApp && <button className={`tab-btn ${activeTab === "cases" ? "active" : ""}`}
              onClick={() => setActiveTab("cases")}>Test Cases</button>}
            {steps && <button className={`tab-btn ${activeTab === "execution" ? "active" : ""}`}
              onClick={() => setActiveTab("execution")}>Execution</button>}
          </div>
          {steps && activeTab === "execution" ? (
            <UnifiedStepView
              title={title}
              sourceFile={sourceFile}
              steps={steps}
              runId={runId}
              runStatus={runStatus}
              headless={runHeadless}
              onExecute={handleExecute}
              onReset={handleReset}
              onBackToEditor={handleBackToEditor}
            />
          ) : activeTab === "script" ? (
            <ScriptEditorPanel onExecute={handleScriptExecute} appId={selectedApp?.id}
              text={scriptText} onTextChange={setScriptText} title={scriptTitle} onTitleChange={setScriptTitle}
              sessionCount={sessionCount} />
          ) : activeTab === "generate" ? (
            <GeneratePanel onAccept={handleAcceptGenerated} />
          ) : activeTab === "cases" && selectedApp ? (
            <TestCasePanel appId={selectedApp.id} onLoadCase={(tc) => { setScriptText(tc.source_text || ""); setScriptTitle(tc.title); setActiveTab("script"); }} />
          ) : null}
        </>
      ) : openCase ? (steps && activeTab === "execution"
        ? <UnifiedStepView title={title} sourceFile={sourceFile} steps={steps} runId={runId} runStatus={runStatus} headless={runHeadless}
            onExecute={handleExecute} onReset={handleBackToEditor} onBackToEditor={handleBackToEditor} />
        : <CasePage key={openCase.id} caseId={openCase.id} request={authFetch} demo={isDemo()} sessionCount={sessionCount} onRun={handleScriptExecute} autoRun={openCase.autoRun} onAutoRan={() => setOpenCase(c => ({ ...c, autoRun: null }))}
            onRefused={(reason, attempt) => noteCase(openCase.id, { status: "not_run", order: attempt, reason })}
            onSaved={(tc) => { setOpenCase(c => ({ ...c, title: tc.title })); setTreeVersion(v => v + 1); }} />
      ) : systemsView ? <ApplicationList onSelect={(a) => { setSelectedApp(a); setActiveTab("script"); }} /> : null}
      </div>
      <footer className="tr-footer"><div className="tr-inner"><span>TestRobin</span><span className="mono">v{appVersion}</span></div></footer>
    </div>
  );
}

// REQ-573 (amended 2026-11-07) clause 8: the report's vocabulary from the engine's result (status and verification method), as backend/report.py reads it
const resultWord = (r) => { const s = String(r?.status || "").toLowerCase(), m = r?.result_data?.verification_method || r?.verification_method || ""; if (["skipped", "pending", "not_run"].includes(s)) return "Not run"; if (s === "error" || ["screenshot_timeout", "ai_error"].includes(m)) return "Execution error"; if (["done", "passed"].includes(s)) return "Passed"; if (["failed", "element_not_found"].includes(s)) return "Failed"; return "Inconclusive"; };
const RESULT_COLORS = { "Passed": "#28a745", "Failed": "#dc3545", "Execution error": "#dc3545", "Not run": "#6c757d", "Inconclusive": "#b06e00" };
// REQ-573 (amended 2026-11-08) clause 6: the report answers 202 while its narrative is being completed (at most about a minute); wait and retry, bounded
const fetchReport = async (runId) => { let resp = await authFetch(`${API_BASE}/reports/${runId}`); for (let i = 0; i < 25 && resp.status === 202; i++) { await new Promise(r => setTimeout(r, 3000)); resp = await authFetch(`${API_BASE}/reports/${runId}`, BACKGROUND); } return resp; };
const REPORT_COMPLETING = "The report is still being completed; try again in a minute.";

function UnifiedStepView({ title, sourceFile, steps, runId, runStatus, headless, onExecute, onReset, onBackToEditor }) {
  const [sessionId, setSessionId] = useState("");
  const [sessionConnected, setSessionConnected] = useState(false);
  const [evidence, setEvidence] = useState(null);
  const [expandedStep, setExpandedStep] = useState(null);
  const [downloading, setDownloading] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [lightboxSrc, setLightboxSrc] = useState(null);
  // REQ-027: two-stage zoom — first open at 80vw (readable), click toggles
  // to native resolution, click again returns to 80vw. Backdrop closes.
  const [lightboxZoomed, setLightboxZoomed] = useState(false);

  // REQ-446 → REQ-453: robust auto-scroll. The original ref-on-conditional
  // pattern (ref={isCurrent ? activeStepRef : null}) is fragile because
  // React reassigns the ref across renders and the useEffect can fire
  // before the new DOM node is attached. Switched to querySelector against
  // a data-step-index attribute on each li — works regardless of render
  // timing and survives across step transitions.
  useEffect(() => {
    const cur = runStatus?.current_step;
    if (!cur) {
      console.log("[REQ-453] auto-scroll skipped: no current_step (runStatus=" +
        JSON.stringify(runStatus?.status) + ")");
      return;
    }
    // Wait one frame for the DOM to reflect the new running state.
    const timer = requestAnimationFrame(() => {
      const el = document.querySelector(`li[data-step-index="${cur - 1}"]`);
      if (el) {
        el.scrollIntoView({ behavior: "smooth", block: "center" });
        console.log("[REQ-453] auto-scrolled to step", cur);
      } else {
        console.log("[REQ-453] step element not found for step", cur,
          "— DOM may not be rendered yet");
      }
    });
    return () => cancelAnimationFrame(timer);
  }, [runStatus?.current_step, runStatus?.status]);

  const isDone = runStatus && (runStatus.status === "completed" || runStatus.status === "aborted" || runStatus.status === "failed");  // REQ-485
  const isRunning = runId && runStatus && !isDone;
  const results = runStatus?.results || [];
  const summary = runStatus?.summary;
  const pct = runStatus?.total_steps > 0 ? (results.length / runStatus.total_steps) * 100 : 0;

  // Poll sessions every 3s — auto-fill first session + track connection status
  useEffect(() => {
    if (isRunning || isDone) return;
    const check = () => {
      authFetch(`${API_BASE}/sessions`, BACKGROUND).then(r => r.json()).then(data => {
        const sessions = data.sessions || [];
        if (!sessionId && sessions.length > 0) setSessionId(sessions[0].session_id);
        setSessionConnected(sessionId ? sessions.some(s => s.session_id === sessionId) : sessions.length > 0);
      }).catch(() => setSessionConnected(false));
    };
    check();
    const iv = setInterval(check, 3000);
    return () => clearInterval(iv);
  }, [sessionId, isRunning, isDone]);

  // REQ-585: clear stale evidence + collapse on ANY new run (runId
  // change), so the previous run's frames can't bleed into the new run's live
  // panel before the first poll lands. gating this on `headless`
  //  leaves a headless→extension bleed (headless is false
  // by the time the extension run's runId lands); ungated is correct for BOTH
  // paths — clearing the prior run's now-invalid evidence/expand-index is a
  // strict improvement, not an extension regression.
  useEffect(() => { setEvidence(null); setExpandedStep(null); setLightboxSrc(null); setLightboxZoomed(false); }, [runId]);

  // Fetch evidence as steps complete (not only when done)
  // REQ-039: tightened from 3000ms — screenshots now appear within ~1s of the
  // backend recording them, instead of lagging 3s behind the agent's actions.
  useEffect(() => {
    if (!runId) return;
    let cancelled = false;  // REQ-585: ignore a late in-flight resolve after runId changes
    const fetchEvidence = () => {
      authFetch(`${API_BASE}/evidence/${runId}`, BACKGROUND)
        .then(r => r.json())
        .then(data => { if (!cancelled && !data.error) setEvidence(data); })
        .catch(() => {});
    };
    fetchEvidence();
    if (!isDone) {
      const iv = setInterval(fetchEvidence, 1000);
      return () => { cancelled = true; clearInterval(iv); };
    }
    return () => { cancelled = true; };
    // REQ-585: deps are [runId, isDone] only. results.length was
    // dropped — it tore down + recreated the 1s interval on every step
    // completion (churn). The 1s poll already catches new per-step frames
    // within ~1s, which is the cadence the live view runs at anyway.
  }, [runId, isDone]);

  // Match by index (results come in order) OR by step_number for backward compat
  const getStepResult = (i) => results[i] || results.find(r => r.step_number === i + 1);
  const getStepEv = (i, stepNum) => evidence?.steps?.[i] || evidence?.steps?.find(s => s.step_number === stepNum);

  const handleDownload = async () => {
    setDownloading(true);
    try {
      const resp = await fetchReport(runId);
      if (resp.status === 202) { alert(REPORT_COMPLETING); return; }
      if (!resp.ok) { alert("Report failed"); return; }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `testrobin_evidence_${runId.slice(0, 8)}.pdf`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) { alert("Report download failed: " + e.message); }
    finally { setDownloading(false); }
  };

  return (
    <>
      <div className="card">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <div>
            <h2 style={{ marginBottom: "4px" }}>{title}</h2>
            <p className="file-info">{sourceFile.startsWith("System: ") ? sourceFile : `Source: ${sourceFile}`} | {steps.length} steps</p>
          </div>
          {isDone && summary && (
            <span className={`status-badge ${summary.failed > 0 ? "failed" : "passed"}`}>
              {summary.failed > 0 ? `${summary.failed} FAILED` : "ALL PASSED"}
            </span>
          )}
          {isRunning && <span className="status-badge running">Running step {runStatus.current_step} of {runStatus.total_steps}</span>}
        </div>
        {isRunning && (
          <div style={{ height: "4px", background: "#ddd", borderRadius: "2px", marginTop: "8px" }}>
            <div style={{ height: "100%", width: `${pct}%`, background: "#0056b3", transition: "width 0.3s" }} />
          </div>
        )}
      </div>

      {/* REQ-586 No-Silent-Green guardrail: loud run-level banner when a headless
          run hit a wall (login/no-session, popup/dialog/download) so an all-green
          run isn't mistaken for a clean test. Gated on the RUN's own mode
          (runStatus.headless) — historical-safe, not the live toggle. */}
      {runStatus?.headless && runStatus?.warnings?.length > 0 && (
        <div className="card" style={{ borderLeft: "4px solid #ff9800", background: "#fff8ec" }}>
          {runStatus.warnings.map((w, i) => (
            <p key={i} style={{ margin: i ? "8px 0 0" : 0, fontSize: "13px", color: "#7a4f00" }}>
              <strong>Headless note:</strong> {w.text}
            </p>
          ))}
        </div>
      )}

      {(() => {
        // REQ-585: the LATEST per-step frame to mirror in the live panel. The
        // per-step "marker" frame already has the click pointer burned in
        // (REQ-049 server-side overlay), so the live view + the PDF agree. The
        // frame advances per step as evidence is polled (the headless engine
        // captures at step/action boundaries, not as a video source).
        let liveStep = -1;
        if (evidence?.steps) {
          for (let i = evidence.steps.length - 1; i >= 0; i--) {
            const s = evidence.steps[i];
            if (s && (s.has_marker_screenshot || s.has_after_screenshot || s.has_before_screenshot)) { liveStep = i; break; }
          }
        }
        let liveSrc = null;
        let liveStepNo = -1;  // REQ-585: label + URL share one derived number
        if (liveStep >= 0) {
          const s = evidence.steps[liveStep];
          const ph = s.has_marker_screenshot ? "marker" : s.has_after_screenshot ? "after" : "before";
          // REQ-585: prefer the evidence record's own step_number over
          // the array index so a sparse steps array can't request the wrong
          // frame (mirrors the getStepEv defensive lookup in this component).
          liveStepNo = s.step_number ?? (liveStep + 1);
          liveSrc = `${API_BASE}/evidence/${runId}/screenshots/${liveStepNo}/${ph}`;
        }
        const stepListUl = (
        <ul className="step-list">
          {steps.map((step, i) => {
            const result = getStepResult(i);
            const ev = result ? getStepEv(i, result.step_number) : null;
            const hasShots = ev && (ev.has_before_screenshot || ev.has_after_screenshot);
            const word = result ? resultWord(result) : null;  // REQ-573 clause 8
            const stepStatus = word ? (word === "Passed" ? "passed" : word === "Failed" || word === "Execution error" ? "failed" : "other") : (isRunning && runStatus.current_step === i + 1 ? "running" : "pending");
            const statusColor = word ? RESULT_COLORS[word] : stepStatus === "running" ? "#0056b3" : "#ccc";
            return (
              <li key={i} className="step-item"
                  data-step-index={i}
                  style={{ borderLeft: `3px solid ${statusColor}`, paddingLeft: "12px", marginBottom: "8px", cursor: hasShots ? "pointer" : "default" }}
                  onClick={() => hasShots && setExpandedStep(expandedStep === i ? null : i)}>
                <div className="step-num" style={{ background: statusColor, color: "#fff" }}>{i + 1}</div>
                <div className="step-desc" style={{ flex: 1 }}>
                  {/* REQ-571: user's editor text (user_text — display-only, never the agent's instruction) over compiled intent; clamped to fit, full on hover */}
                  <span className="step-label" title={step.user_text || step.title || step.description || step.intent || ""}>{step.user_text || step.title || step.description || step.intent || "(empty)"}</span>
                  {step.expected_result && <div className="file-info">Expected: {step.expected_result}</div>}
                  {result?.error && <div style={{ color: "#dc3545", fontSize: "12px" }}>{result.error}</div>}
                </div>
                {word && <span style={{ color: statusColor, fontWeight: 600, fontSize: "13px" }}>{word}</span>}
                {stepStatus === "running" && <span style={{ color: "#0056b3", fontSize: "12px" }}>running...</span>}
                {hasShots && <span className="ev-icon" title="Click to view screenshots">[img]</span>}
                {expandedStep === i && ev && (
                  <div className="ev-detail" onClick={e => e.stopPropagation()}>
                    <div className="ev-shots">
                      {ev.has_before_screenshot && (
                        <div className="ev-shot"><div className="ev-label">{ev.actions === 0 ? "Checked" : "Before"}</div>
                          <RunImage src={`${API_BASE}/evidence/${runId}/screenshots/${i + 1}/before`} alt="Before"
                            style={{ cursor: "pointer" }}
                            onClick={() => setLightboxSrc(`${API_BASE}/evidence/${runId}/screenshots/${i + 1}/before`)} /></div>
                      )}
                      {/* REQ-420: "Marker" shows where the AI was targeting —
                          live Shadow-DOM marker from REQ-052 confirmation, or
                          REQ-049 synthetic red-dot overlay fallback. */}
                      {ev.has_marker_screenshot && (
                        <div className="ev-shot"><div className="ev-label">Marker</div>
                          <RunImage src={`${API_BASE}/evidence/${runId}/screenshots/${i + 1}/marker`} alt="Marker"
                            style={{ cursor: "pointer" }}
                            onClick={() => setLightboxSrc(`${API_BASE}/evidence/${runId}/screenshots/${i + 1}/marker`)} /></div>
                      )}
                      {ev.has_after_screenshot && (
                        <div className="ev-shot"><div className="ev-label">After</div>
                          <RunImage src={`${API_BASE}/evidence/${runId}/screenshots/${i + 1}/after`} alt="After"
                            style={{ cursor: "pointer" }}
                            onClick={() => setLightboxSrc(`${API_BASE}/evidence/${runId}/screenshots/${i + 1}/after`)} /></div>
                      )}
                    </div>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
        );
        // REQ-585: extension runs render the existing stacked list (unchanged);
        // headless runs get a side-by-side live view of the headless screen.
        if (!headless) return <div className="card">{stepListUl}</div>;
        return (
          <div className="exec-split">
            <div className="card exec-steps">{stepListUl}</div>
            <div className="card exec-live">
              <div className="exec-live-head">
                Live — headless browser{isRunning && liveStep >= 0 ? ` · step ${liveStepNo}` : isDone ? " · done" : ""}
              </div>
              {liveSrc
                ? <RunImage className="exec-live-img" src={liveSrc} alt="Live headless screen"
                       title="Click for fullscreen" onClick={() => setLightboxSrc(liveSrc)} />
                : <div className="exec-live-empty">{isRunning ? "Starting headless browser…" : "No frame yet"}</div>}
            </div>
          </div>
        );
      })()}

      <div className="actions">
        {isRunning && (
          <button className="btn" style={{ background: stopping ? "#999" : "#dc3545", color: "#fff" }}
            disabled={stopping}
            onClick={() => { setStopping(true); authFetch(`${API_BASE}/runs/${runId}/stop`, { method: "POST" }).catch(() => {}); }}>
            {stopping ? "Stopping..." : "Stop Run"}
          </button>
        )}
        {isDone && (
          <>
            <button className="btn btn-primary" onClick={handleDownload} disabled={downloading}>
              {downloading ? "Preparing report..." : "Download Report"}
            </button>
            <button className="btn" style={{ background: "#e9ecef", color: "#333" }} onClick={onBackToEditor}>
              Back to Editor
            </button>
            <button className="btn btn-secondary" onClick={onReset}>
              New Test
            </button>
          </>
        )}
      </div>

      {lightboxSrc && (
        <div onClick={() => { setLightboxSrc(null); setLightboxZoomed(false); }}
          style={{ position: "fixed", top: 0, left: 0, right: 0, bottom: 0,
            background: "rgba(0,0,0,0.85)", display: "flex", alignItems: "center",
            justifyContent: "center", zIndex: 9999, cursor: "pointer", padding: "20px",
            overflow: lightboxZoomed ? "auto" : "hidden" }}>
          <RunImage src={lightboxSrc} alt="Screenshot"
            title={lightboxZoomed ? "Click to fit" : "Click for native resolution"}
            style={lightboxZoomed
              ? { maxWidth: "none", maxHeight: "none", borderRadius: "4px",
                  boxShadow: "0 4px 24px rgba(0,0,0,0.5)", cursor: "zoom-out" }
              : { maxWidth: "80vw", maxHeight: "80vh", objectFit: "contain",
                  borderRadius: "4px", boxShadow: "0 4px 24px rgba(0,0,0,0.5)",
                  cursor: "zoom-in" }}
            onClick={(e) => {
              e.stopPropagation();
              setLightboxZoomed(z => !z);
            }} />
          <div style={{ position: "absolute", top: "16px", right: "24px",
            color: "#fff", fontSize: "28px", cursor: "pointer", lineHeight: 1 }}
            onClick={(e) => {
              e.stopPropagation();
              setLightboxSrc(null);
              setLightboxZoomed(false);
            }}>x</div>
        </div>
      )}
    </>
  );
}

function GeneratePanel({ onAccept }) {
  const [requirements, setRequirements] = useState("");
  const [generating, setGenerating] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [expanded, setExpanded] = useState(null);

  const handleGenerate = async () => {
    if (!requirements.trim()) return;
    setGenerating(true);
    setError(null);
    setResult(null);
    try {
      const resp = await authFetch(`${API_BASE}/test-cases/generate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ requirements }),
      });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      setResult(data);
    } catch (e) {
      if (!_signingOut) setError(`Generation failed: ${e.message}`);
    } finally {
      setGenerating(false);
    }
  };

  const handleReject = (index) => {
    setResult((prev) => ({
      ...prev,
      test_cases: prev.test_cases.filter((_, i) => i !== index),
      count: prev.count - 1,
    }));
    if (expanded === index) setExpanded(null);
  };

  return (
    <>
      <div className="card">
        <h2>Generate from Requirements</h2>
        <textarea
          className="step-edit"
          placeholder={randomPlaceholder("requirements")}
          value={requirements}
          onChange={(e) => setRequirements(e.target.value)}
          rows={6}
          style={{ resize: "vertical" }}
        />
        <div className="actions">
          <button className="btn btn-primary" onClick={handleGenerate} disabled={generating || !requirements.trim()}>
            {generating ? "Generating..." : "Generate Test Cases"}
          </button>
        </div>
      </div>

      {error && (
        <div className="card" style={{ borderLeft: "3px solid #dc3545" }}>
          <p style={{ color: "#dc3545" }}>{error}</p>
        </div>
      )}

      {result && result.test_cases.length > 0 && (
        <div className="card">
          <h2>{result.count} Test Cases Generated</h2>
          <p className="file-info">Source: {result.source}</p>
          {result.test_cases.map((tc, i) => (
            <div key={i} className="tc-card">
              <div className="tc-header" onClick={() => setExpanded(expanded === i ? null : i)}>
                <span className={`cat-badge ${tc.category}`}>{tc.category.replace("_", " ")}</span>
                <span className="tc-title">{tc.title}</span>
                <span style={{ color: "#999" }}>{expanded === i ? "\u25BE" : "\u25B8"}</span>
              </div>
              {expanded === i && (
                <div className="tc-body">
                  {tc.preconditions && <p className="file-info">Preconditions: {tc.preconditions}</p>}
                  <ul className="step-list">
                    {tc.steps.map((step, j) => (
                      <li key={j} className="step-item">
                        <div className="step-num">{step.step_number}</div>
                        <div className="step-desc">
                          {/* REQ-571: clamp the label to fit, full text on hover */}
                          <span className="step-label" title={step.user_text || step.title || step.description || step.intent || ""}>{step.user_text || step.title || step.description || step.intent || "(empty)"}</span>
                          {step.expected_result && <div className="file-info">Expected: {step.expected_result}</div>}
                          {step.test_data && <div className="file-info">Data: {step.test_data}</div>}
                        </div>
                      </li>
                    ))}
                  </ul>
                  <div className="actions">
                    <button className="btn btn-success" onClick={() => onAccept(tc.title, tc.steps)}>Accept</button>
                    <button className="btn btn-danger" onClick={() => handleReject(i)}>Reject</button>
                  </div>
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </>
  );
}

function GapAnalysisPanel() {
  const [requirements, setRequirements] = useState("");
  const [testCaseText, setTestCaseText] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [expanded, setExpanded] = useState(null);

  const handleAnalyze = async () => {
    if (!requirements.trim()) return;
    setAnalyzing(true);
    setError(null);
    setResult(null);
    try {
      const testCases = testCaseText.split("\n")
        .filter((l) => l.trim())
        .map((l) => ({ title: l.trim(), steps: [], category: "happy_path" }));
      const resp = await authFetch(`${API_BASE}/test-cases/gaps`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ requirements, test_cases: testCases }),
      });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      setResult(data);
    } catch (e) {
      if (!_signingOut) setError(`Analysis failed: ${e.message}`);
    } finally {
      setAnalyzing(false);
    }
  };

  const s = result?.summary;
  const covPct = s ? s.coverage_pct : 0;
  const barColor = covPct >= 80 ? "#198754" : covPct >= 50 ? "#ffc107" : "#dc3545";

  return (
    <>
      <div className="card">
        <h2>Gap Analysis</h2>
        <p className="file-info" style={{ marginBottom: "8px" }}>Compare requirements against existing test cases to find coverage gaps.</p>
        <textarea
          className="step-edit"
          placeholder={randomPlaceholder("requirements")}
          value={requirements}
          onChange={(e) => setRequirements(e.target.value)}
          rows={5}
          style={{ resize: "vertical", marginBottom: "8px" }}
        />
        <textarea
          className="step-edit"
          placeholder={randomPlaceholder("testcases")}
          value={testCaseText}
          onChange={(e) => setTestCaseText(e.target.value)}
          rows={4}
          style={{ resize: "vertical" }}
        />
        <div className="actions">
          <button className="btn btn-primary" onClick={handleAnalyze} disabled={analyzing || !requirements.trim()}>
            {analyzing ? "Analyzing..." : "Analyze Coverage"}
          </button>
        </div>
      </div>

      {error && (
        <div className="card" style={{ borderLeft: "3px solid #dc3545" }}>
          <p style={{ color: "#dc3545" }}>{error}</p>
        </div>
      )}

      {result && s && (
        <div className="card">
          <h2>Coverage: {covPct}%</h2>
          <div className="cov-bar">
            <div className="cov-bar-fill" style={{ width: `${covPct}%`, background: barColor }} />
          </div>
          <div className="cov-summary">
            <div className="cov-stat"><div className="num">{s.total_requirements}</div><div className="label">Total</div></div>
            <div className="cov-stat"><div className="num" style={{ color: "#198754" }}>{s.fully_covered}</div><div className="label">Fully Covered</div></div>
            <div className="cov-stat"><div className="num" style={{ color: "#ffda6a" }}>{s.partially_covered}</div><div className="label">Partial</div></div>
            <div className="cov-stat"><div className="num" style={{ color: "#dc3545" }}>{s.not_covered}</div><div className="label">Not Covered</div></div>
          </div>
          <p className="file-info">Source: {result.source}</p>
        </div>
      )}

      {result && result.coverage.map((item, i) => (
        <div key={i} className="cov-item" onClick={() => setExpanded(expanded === i ? null : i)}>
          <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
            <span className={`cov-badge ${item.status}`}>{item.status.replace("_", " ")}</span>
            <span className="cov-req">{item.requirement}</span>
            <span style={{ color: "#999" }}>{expanded === i ? "\u25BE" : "\u25B8"}</span>
          </div>
          {expanded === i && (
            <div style={{ marginTop: "8px", paddingLeft: "8px", borderLeft: "2px solid #ddd" }}>
              {item.covered_by.length > 0 && (
                <p className="file-info">Covered by: {item.covered_by.join(", ")}</p>
              )}
              {item.missing_scenarios.length > 0 && (
                <div style={{ marginTop: "4px" }}>
                  <p style={{ fontSize: "12px", color: "#dc3545" }}>Missing:</p>
                  <ul style={{ paddingLeft: "16px", fontSize: "12px", color: "#dc3545" }}>
                    {item.missing_scenarios.map((m, j) => <li key={j}>{m}</li>)}
                  </ul>
                </div>
              )}
              {item.suggested_tests.length > 0 && (
                <div style={{ marginTop: "4px" }}>
                  <p style={{ fontSize: "12px", color: "#0056b3" }}>Suggested tests:</p>
                  <ul style={{ paddingLeft: "16px", fontSize: "12px" }}>
                    {item.suggested_tests.map((t, j) => (
                      <li key={j}><span className={`cat-badge ${t.category}`}>{t.category.replace("_", " ")}</span> {t.title} — {t.reason}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </div>
      ))}
    </>
  );
}

function RunHistoryPanel({ appId }) {
  const [runs, setRuns] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [expanded, setExpanded] = useState(null);
  const [downloadingId, setDownloadingId] = useState(null);

  useEffect(() => {
    setLoading(true);
    const url = appId ? `${API_BASE}/runs?app_id=${appId}` : `${API_BASE}/runs`;
    authFetch(url)
      .then((r) => r.json())
      .then((data) => { setRuns(data.runs || []); setLoading(false); })
      .catch((e) => { if (!_signingOut) setError(`Failed to load runs: ${e.message}`); setLoading(false); });
  }, [appId]);

  const fmtTime = (ts) => {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    return d.toLocaleString();
  };

  const statusColor = (s) => {
    if (s === "completed") return "#198754";
    if (s === "aborted") return "#dc3545";
    if (s === "failed") return "#b02a37";  // REQ-485: crash-terminal, distinct darker red
    if (s === "running") return "#0056b3";
    return "#aaa";
  };

  const handleDownload = async (runId) => {
    setDownloadingId(runId);
    try {
      const resp = await fetchReport(runId);
      if (resp.status === 202) { alert(REPORT_COMPLETING); return; }
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        alert(err.error || `Report failed (${resp.status})`);
        return;
      }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `testrobin_evidence_${runId.slice(0, 8)}.pdf`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) { alert("Report download failed: " + e.message); }
    finally { setDownloadingId(null); }
  };

  if (loading) return <div className="card"><p>Loading runs...</p></div>;
  if (error) return <div className="card" style={{ borderLeft: "3px solid #dc3545" }}><p style={{ color: "#dc3545" }}>{error}</p></div>;
  if (!runs || runs.length === 0) return <div className="card"><p style={{ color: "#999" }}>No runs yet. Execute a test case to see history here.</p></div>;

  return (
    <>
      <div className="card">
        <h2>Run History ({runs.length}){appId ? "" : " — All Apps"}</h2>
      </div>
      {runs.map((run, i) => (
        <div key={run.run_id} className="hist-item" onClick={() => setExpanded(expanded === i ? null : i)}>
          <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
            <span className="status-badge" style={{ background: "rgba(0,0,0,0.06)", color: statusColor(run.status) }}>{run.status}</span>
            <span style={{ flex: 1, fontSize: "14px" }}>{run.title || run.run_id.slice(0, 8)}</span>
            <span style={{ fontSize: "12px", color: "#999" }}>{run.total_steps} steps</span>
            <span style={{ fontSize: "12px", color: "#999" }}>{fmtTime(run.started_at)}</span>
            <span style={{ color: "#999" }}>{expanded === i ? "\u25BE" : "\u25B8"}</span>
          </div>
          {expanded === i && (
            <div style={{ marginTop: "8px", paddingLeft: "8px", borderLeft: "2px solid #ddd" }}>
              <p className="file-info">Session: {run.session_id}</p>
              <p className="file-info">Started: {fmtTime(run.started_at)}</p>
              <p className="file-info">Finished: {fmtTime(run.finished_at)}</p>
              {run.summary && (
                <p className="file-info">
                  {run.summary.passed} passed, {run.summary.failed} failed, {run.summary.skipped} skipped, {run.summary.errors} errors
                </p>
              )}
              <div className="actions" style={{ marginTop: "8px" }}>
                <button className="btn btn-primary" onClick={(e) => { e.stopPropagation(); handleDownload(run.run_id); }} disabled={downloadingId === run.run_id}>
                  {downloadingId === run.run_id ? "Preparing report..." : "Download Report"}
                </button>
              </div>
            </div>
          )}
        </div>
      ))}
    </>
  );
}

function AppDocuments({ appId }) {
  const [docs, setDocs] = useState([]);
  const [uploading, setUploading] = useState(false);
  const [expanded, setExpanded] = useState(true);
  const fileRef = useRef(null);

  const fmtSize = (bytes) => {
    if (!bytes) return "";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  };

  const loadDocs = () => {
    authFetch(`/applications/${appId}/documents`)
      .then((r) => r.json())
      .then((data) => setDocs(data.documents || []))
      .catch(() => {});
  };

  useEffect(() => { loadDocs(); }, [appId]);

  const handleUpload = async (file) => {
    if (!file) return;
    setUploading(true);
    const form = new FormData();
    form.append("file", file);
    try {
      await authFetch(`/applications/${appId}/documents?doc_type=additional`, { method: "POST", body: form });
      loadDocs();
    } catch (e) { /* ignore */ }
    finally { setUploading(false); }
  };

  const handleDelete = async (docId, filename) => {
    if (!confirm(`Remove "${filename}"?`)) return;
    await authFetch(`/applications/${appId}/documents/${docId}`, { method: "DELETE" }).catch(() => {});
    loadDocs();
  };

  return (
    <div className="card">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", cursor: "pointer" }} onClick={() => setExpanded(!expanded)}>
        <h2 style={{ margin: 0 }}>Documents ({docs.length})</h2>
        <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
          {!isDemo() && <button className="btn btn-primary" style={{ padding: "3px 10px", fontSize: "12px" }} onClick={(e) => { e.stopPropagation(); fileRef.current?.click(); }} disabled={uploading}>
            {uploading ? "Uploading..." : "Upload"}
          </button>}
          <span style={{ color: "#999" }}>{expanded ? "\u25BE" : "\u25B8"}</span>
        </div>
      </div>
      <input ref={fileRef} type="file" accept=".pdf,.docx,.txt,.csv,.json" onChange={(e) => { if (e.target.files[0]) handleUpload(e.target.files[0]); e.target.value = ""; }} style={{ display: "none" }} />
      {expanded && (
        <div style={{ marginTop: "12px" }}>
          {docs.length === 0 ? (
            <p style={{ color: "#999", fontSize: "13px" }}>No documents yet. Upload architecture docs, requirements, or specs to give AI context about this system.</p>
          ) : docs.map((doc) => (
            <div key={doc.id} className="step-item" style={{ marginBottom: "4px" }}>
              <div className="step-desc">
                {doc.filename}
                <span style={{ color: "#999", fontSize: "12px", marginLeft: "8px" }}>{doc.doc_type}</span>
                {doc.file_size_bytes && <span style={{ color: "#999", fontSize: "12px", marginLeft: "8px" }}>{fmtSize(doc.file_size_bytes)}</span>}
              </div>
              {!isDemo() && <button className="btn btn-danger" style={{ padding: "2px 8px", fontSize: "11px" }} onClick={() => handleDelete(doc.id, doc.filename)}>Remove</button>}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function TestCaseEditor({ tc, onSaved, onCancel }) {
  const [title, setTitle] = useState(tc.title);
  const [stepsText, setStepsText] = useState(JSON.stringify(tc.steps || [], null, 2));
  const [recompile, setRecompile] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  const handleSave = async () => {
    setSaving(true);
    setError(null);
    let parsedSteps;
    try { parsedSteps = JSON.parse(stepsText); } catch (e) { setError("Invalid JSON in steps"); setSaving(false); return; }
    try {
      const resp = await authFetch(`/test-cases/${tc.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title, steps: parsedSteps, recompile }),
      });
      const data = await resp.json();
      if (resp.ok) { onSaved(data); } else { setError(data.error || "Save failed"); }
    } catch (e) { if (!_signingOut) setError(e.message); }
    setSaving(false);
  };

  return (
    <div style={{ padding: "8px 0" }}>
      <div style={{ marginBottom: "6px" }}>
        <label style={{ fontSize: "12px", color: "#666" }}>Title</label>
        <input type="text" value={title} onChange={(e) => setTitle(e.target.value)} style={{ width: "100%", padding: "4px 8px", border: "1px solid #ccc", borderRadius: "4px", fontSize: "13px" }} />
      </div>
      <div style={{ marginBottom: "6px" }}>
        <label style={{ fontSize: "12px", color: "#666" }}>Steps (JSON)</label>
        <textarea value={stepsText} onChange={(e) => setStepsText(e.target.value)} rows={8} style={{ width: "100%", padding: "4px 8px", border: "1px solid #ccc", borderRadius: "4px", fontSize: "12px", fontFamily: "monospace" }} />
      </div>
      <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
        <label style={{ fontSize: "12px", color: "#666" }}>
          <input type="checkbox" checked={recompile} onChange={(e) => setRecompile(e.target.checked)} style={{ marginRight: "4px" }} />
          Re-compile after save
        </label>
        <button className="btn btn-primary" style={{ padding: "3px 12px", fontSize: "12px" }} onClick={handleSave} disabled={saving}>{saving ? "Saving..." : "Save"}</button>
        <button className="btn" style={{ padding: "3px 12px", fontSize: "12px", background: "#ddd", color: "#333" }} onClick={onCancel}>Cancel</button>
      </div>
      {error && <p style={{ color: "#dc3545", fontSize: "12px", marginTop: "4px" }}>{error}</p>}
    </div>
  );
}

function TestCasePanel({ appId, onLoadCase }) {
  const [cases, setCases] = useState([]);
  const [loading, setLoading] = useState(true);
  const [editingId, setEditingId] = useState(null);
  const [selected, setSelected] = useState(new Set());
  const [batchStatus, setBatchStatus] = useState(null);

  const loadCases = () => {
    setLoading(true);
    authFetch(`/applications/${appId}/test-cases`)
      .then((r) => r.json())
      .then((data) => { setCases(data.test_cases || []); setLoading(false); })
      .catch(() => setLoading(false));
  };

  useEffect(() => { loadCases(); setSelected(new Set()); }, [appId]);

  const handleDelete = async (tcId) => {
    await authFetch(`/test-cases/${tcId}`, { method: "DELETE" }).catch(() => {});
    setEditingId(null);
    selected.delete(tcId);
    setSelected(new Set(selected));
    loadCases();
  };

  const toggleSelect = (tcId) => {
    const next = new Set(selected);
    if (next.has(tcId)) next.delete(tcId); else next.add(tcId);
    setSelected(next);
  };

  const handleBatchRun = async () => {
    if (selected.size === 0) return;
    setBatchStatus("Starting batch...");
    try {
      const sessResp = await authFetch("/sessions");
      const sessions = (await sessResp.json()).sessions || [];
      if (sessions.length === 0) { setBatchStatus("No connected session"); return; }
      const resp = await authFetch("/runs/start-batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessions[0].session_id, test_case_ids: [...selected], app_id: appId }),
      });
      const data = await resp.json();
      if (resp.ok) { setBatchStatus(`Batch started: ${data.test_case_count} test cases`); setSelected(new Set()); }
      else { setBatchStatus(data.error || "Batch failed"); }
    } catch (e) { if (!_signingOut) setBatchStatus(e.message); }
  };

  if (loading) return <div className="card"><p style={{ color: "#999" }}>Loading test cases...</p></div>;

  return (
    <div className="card">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <h2>Test Cases ({cases.length})</h2>
        {selected.size > 0 && !isDemo() && (
          <button className="btn btn-primary" style={{ padding: "4px 14px", fontSize: "12px" }} onClick={handleBatchRun}>Run Selected ({selected.size})</button>
        )}
      </div>
      {batchStatus && <p style={{ color: "#0056b3", fontSize: "12px", marginBottom: "8px" }}>{batchStatus}</p>}
      {cases.length === 0 ? (
        <p style={{ color: "#999" }}>No test cases yet. Upload or generate one to get started.</p>
      ) : (
        cases.map((tc) => (
          <div key={tc.id} className="app-card" style={{ cursor: "default" }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
                <input type="checkbox" checked={selected.has(tc.id)} onChange={() => toggleSelect(tc.id)} />
                <div>
                  <strong>{tc.title}</strong>
                  <span style={{ marginLeft: "12px", color: "#999", fontSize: "12px" }}>{tc.source} | {tc.status} | v{tc.version || 1} | {(tc.steps || []).length} steps</span>
                </div>
              </div>
              <div>
                {!isDemo() && <button className="btn" style={{ padding: "2px 8px", fontSize: "11px", marginRight: "6px", background: "#e9ecef", color: "#333" }} onClick={() => setEditingId(editingId === tc.id ? null : tc.id)}>{editingId === tc.id ? "Close" : "Edit"}</button>}
                {tc.compiled_actions && (
                  <button className="btn btn-primary" style={{ padding: "2px 10px", fontSize: "11px", marginRight: "6px" }} onClick={() => onLoadCase && onLoadCase(tc)}>Load</button>
                )}
                {!isDemo() && <button className="btn btn-danger" style={{ padding: "2px 8px", fontSize: "11px" }} onClick={() => handleDelete(tc.id)}>Delete</button>}
              </div>
            </div>
            {editingId === tc.id && (
              <TestCaseEditor tc={tc} onSaved={(updated) => { setEditingId(null); loadCases(); }} onCancel={() => setEditingId(null)} />
            )}
          </div>
        ))
      )}
    </div>
  );
}

function ScriptEditorPanel({ onExecute, appId, text, onTextChange, title, onTitleChange, sessionCount }) {
  const [executing, setExecuting] = useState(false);
  // REQ-586: headless is the DEFAULT execution mode (server-side, no install,
  // no window to lose). The extension — the user's OWN browser, the only way to
  // reach targets behind their login/session or on their internal network — is
  // an explicit opt-in. `headless` defaults true; the toggle below opts INTO the
  // extension, so checked = use-my-own-browser = !headless.
  const [headless, setHeadless] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState(null);
  const [fileHandle, setFileHandle] = useState(null); // File System Access API handle
  const [saveStatus, setSaveStatus] = useState(null); // "saved" briefly after successful save
  const saveTimerRef = useRef(null);
  const textareaRef = useRef(null);
  const lineNumRef = useRef(null);
  const fileRef = useRef(null);

  useEffect(() => () => { if (saveTimerRef.current) clearTimeout(saveTimerRef.current); }, []);

  const lineCount = Math.max((text.match(/\n/g) || []).length + 1, 12);
  const lineNums = Array.from({ length: lineCount }, (_, i) => i + 1).join("\n");

  const handleExecute = async () => {
    if (!text.trim()) return;
    // REQ-584: a headless run executes server-side with NO extension — skip the session gate.
    if (!headless && sessionCount < 1) { setError("No browser connected. Open the TestRobin extension and click Connect."); return; }
    setExecuting(true);
    setError(null);
    try {
      // Step 1: Compile script to steps
      const compileResp = await authFetch(`${API_BASE}/test-cases/compile-text`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, title, app_id: appId || "" }),
      });
      const compileData = await compileResp.json();
      if (!compileResp.ok || compileData.error) { setError(compileData.error || compileData.detail || `Compile error (${compileResp.status})`); return; }
      if (!Array.isArray(compileData.steps) || compileData.steps.length === 0) { setError("No executable steps found in script"); return; }

      // Step 2: pick the transport. Headless needs NO extension session; the
      // extension path auto-picks the first connected session as before.
      let sessionId;
      if (headless) {
        sessionId = "headless-" + Date.now();
      } else {
        const sessResp = await authFetch(`${API_BASE}/sessions`);
        const sessData = await sessResp.json();
        const sessions = sessData.sessions || [];
        if (sessions.length === 0) { setError("No browser session connected. Open the extension and click Connect."); return; }
        sessionId = sessions[0].session_id;
      }

      // Step 3: Start execution
      onExecute(compileData.title, compileData.steps, sessionId, text, headless);
    } catch (e) {
      if (!_signingOut) setError(`Execute failed: ${e.message}`);
    } finally {
      setExecuting(false);
    }
  };

  const handleImport = async () => {
    setUploading(true);
    setError(null);
    try {
      // Use File System Access API to get a persistent file handle
      // REQ-516: skip the picker in cross-origin iframes (Google Sites embed)
      // — the call would throw "Cross origin sub frames aren't allowed to show
      // a file picker". The hidden-<input type=file> fallback below works in
      // iframes and is what the rest of the planet uses.
      if (window.showOpenFilePicker && !IN_IFRAME) {
        const [handle] = await window.showOpenFilePicker({
          types: [{ description: "Test scripts", accept: { "text/*": [".txt", ".csv", ".json"] } }],
          multiple: false,
        });
        setFileHandle(handle);
        const file = await handle.getFile();
        // For plain text files, load directly into editor
        if (file.name.endsWith(".txt") || file.name.endsWith(".csv") || file.name.endsWith(".json")) {
          const content = await file.text();
          onTextChange(content);
          onTitleChange(file.name.replace(/\.[^.]+$/, ""));
        } else {
          // For PDF/DOCX, use server-side parsing
          const form = new FormData();
          form.append("file", file);
          const resp = await authFetch(`${API_BASE}/test-cases/parse-to-text`, { method: "POST", body: form });
          const data = await resp.json();
          if (data.error) { setError(data.error); return; }
          onTextChange(data.text || "");
          onTitleChange(data.title || file.name);
        }
      } else {
        // Fallback for browsers without File System Access API
        fileRef.current?.click();
      }
    } catch (e) {
      if (e.name !== "AbortError") setError(`Import failed: ${e.message}`);
    } finally {
      setUploading(false);
    }
  };

  const handleFileUploadFallback = async (file) => {
    if (!file) return;
    setUploading(true);
    setError(null);
    try {
      const form = new FormData();
      form.append("file", file);
      const resp = await authFetch(`${API_BASE}/test-cases/parse-to-text`, { method: "POST", body: form });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      onTextChange(data.text || "");
      onTitleChange(data.title || file.name);
    } catch (e) {
      if (!_signingOut) setError(`Import failed: ${e.message}`);
    } finally {
      setUploading(false);
    }
  };

  const handleSave = async () => {
    if (!text.trim()) return;
    setError(null);
    setSaveStatus(null);
    // REQ-516: track which branch actually ran in a local
    // variable so the status assignment doesn't rely on the React state
    // closure (which would see stale `fileHandle` and `setFileHandle`
    // values for a first-time save). Explicit branch tagging avoids
    // that failure.
    let savePath = null;
    try {
      if (fileHandle) {
        const fileName = fileHandle.name || "(unknown)";
        console.log(`[TestRobin] Save: writing ${text.length} chars to "${fileName}"`);
        const writable = await Promise.race([
          fileHandle.createWritable(),
          new Promise((_, reject) => setTimeout(() => reject(new Error("Save timed out — file may have been moved or permissions revoked. Try Import again.")), 3000)),
        ]);
        await writable.write(text);
        await writable.close();
        console.log(`[TestRobin] Save: successfully wrote to "${fileName}"`);
        savePath = "saved";  // in-place write via persistent handle
      // REQ-516: same iframe block as Import — skip showSaveFilePicker in
      // cross-origin iframes and fall through to the blob-download path so
      // the script is saveable from inside Google Sites. UX is "saved to
      // Downloads" instead of a Save-As dialog, which is the only
      // browser-allowed save UX from within an iframe.
      } else if (window.showSaveFilePicker && !IN_IFRAME) {
        const handle = await window.showSaveFilePicker({
          suggestedName: (title || "test_script") + ".txt",
          types: [{ description: "Text file", accept: { "text/plain": [".txt"] } }],
        });
        setFileHandle(handle);
        const writable = await handle.createWritable();
        await writable.write(text);
        await writable.close();
        savePath = "saved";  // first-time Save-As via picker
      } else {
        // REQ-516: defer revocation by one tick so the
        // synchronous a.click() can fully kick off the download before
        // the URL is invalidated (immediate revoke is a known race in
        // some browsers). setTimeout also guarantees revocation runs
        // even if click() throws under a strict iframe sandbox policy —
        // the URL would otherwise leak.
        const blob = new Blob([text], { type: "text/plain" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = (title || "test_script") + ".txt";
        try {
          a.click();
        } finally {
          setTimeout(() => URL.revokeObjectURL(url), 0);
        }
        savePath = "downloaded";  // iframe context OR browser lacks FSA API
      }
      // Visual confirmation — uses the local `savePath` variable tagged in
      // each branch above. Previously inferred from
      // `fileHandle` + `IN_IFRAME` + `!window.showSaveFilePicker`, but
      // `fileHandle` was stale in the first-time-save closure and the
      // nested ternary just-happened to evaluate correctly. Local-variable
      // tagging is explicit and immune to React-state staleness.
      if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
      setSaveStatus(savePath);
      saveTimerRef.current = setTimeout(() => setSaveStatus(null), 2000);
    } catch (e) {
      if (e.name === "AbortError") return; // user cancelled picker
      setFileHandle(null); // reset stale handle
      setError(`Save failed: ${e.message}`);
    }
  };

  const handleScroll = () => {
    if (lineNumRef.current && textareaRef.current) {
      lineNumRef.current.scrollTop = textareaRef.current.scrollTop;
    }
  };

  return (
    <div className="card">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "8px" }}>
        <h2 style={{ margin: 0 }}>Script Editor</h2>
        {!isDemo() && <div style={{ display: "flex", gap: "6px" }}>
          <button className="btn" style={{ background: "#e9ecef", color: "#333", fontSize: "12px", padding: "4px 12px" }}
            onClick={handleImport} disabled={uploading}>
            {uploading ? "Loading..." : "Import"}
          </button>
          <button className="btn" style={{ background: "#e9ecef", color: "#333", fontSize: "12px", padding: "4px 12px" }}
            onClick={handleSave} disabled={!text.trim()}>
            {fileHandle ? "Save" : "Save As"}
          </button>
          {saveStatus === "saved" && <span style={{ fontSize: "11px", color: "#28a745", alignSelf: "center" }}>Saved</span>}
          {saveStatus === "downloaded" && <span title="Saved to your Downloads folder (browser doesn't allow Save-As inside an embedded iframe)" style={{ fontSize: "11px", color: "#28a745", alignSelf: "center" }}>Downloaded</span>}
          <input ref={fileRef} type="file" accept=".csv,.json,.txt,.pdf,.docx"
            onChange={(e) => { if (e.target.files[0]) handleFileUploadFallback(e.target.files[0]); e.target.value = ""; }}
            style={{ display: "none" }} />
        </div>}
      </div>
      <p className="file-info" style={{ marginBottom: "8px" }}>{isDemo()
        ? "Live demo: this test case is read-only. Click Execute to run it in TestRobin's browser and watch it live."
        : "Write test steps in plain text, or import a file. Click Execute to run."}</p>
      <input
        className="step-edit"
        placeholder="Script title (e.g., 'Monthly Report Generation')"
        value={title}
        readOnly={isDemo()}
        onChange={(e) => onTitleChange(e.target.value)}
        style={{ marginBottom: "8px" }}
      />
      <div style={{ display: "flex", border: "1px solid #ccc", borderRadius: "4px", overflow: "hidden", fontFamily: "'SF Mono','Fira Code','Consolas',monospace", fontSize: "13px" }}>
        <div
          ref={lineNumRef}
          style={{ background: "#f5f5f5", color: "#999", padding: "8px 8px 8px 4px", textAlign: "right",
            lineHeight: "1.5", userSelect: "none", minWidth: "36px", overflow: "hidden", whiteSpace: "pre",
            borderRight: "1px solid #ddd" }}
        >{lineNums}</div>
        <textarea
          ref={textareaRef}
          value={text}
          readOnly={isDemo()}
          onChange={(e) => onTextChange(e.target.value)}
          onScroll={handleScroll}
          placeholder={"1. Navigate to https://example.com\n2. Click on the login button\n3. Type username in the email field\n4. Type password in the password field\n5. Click Sign In\n6. Verify the dashboard loads"}
          rows={12}
          style={{ flex: 1, border: "none", outline: "none", resize: "vertical", padding: "8px",
            lineHeight: "1.5", fontFamily: "inherit", fontSize: "inherit" }}
        />
      </div>
      {error && <p style={{ color: "#dc3545", fontSize: "12px", marginTop: "8px" }}>{error}</p>}
      <div className="actions">
        <button className="btn btn-primary" onClick={handleExecute}
          disabled={executing || !text.trim() || (!headless && sessionCount < 1)}
          title={(!headless && sessionCount < 1) ? "Connect the extension, or uncheck 'Use my own browser' to run headless" : ""}>
          {executing ? "Starting..." : (headless ? "Execute" : "Execute (extension)")}
        </button>
        {!isDemo() && <label style={{ marginLeft: "10px", fontSize: "12px", color: "#333", cursor: "pointer", userSelect: "none" }}
          title="REQ-586: runs headless by default (server-side, no install). Check this to drive your OWN browser via the extension — needed for sites behind your login or on your internal network.">
          <input type="checkbox" checked={!headless} onChange={(e) => setHeadless(!e.target.checked)}
            style={{ marginRight: "4px", verticalAlign: "middle" }} />
          Use my own browser (extension)
        </label>}
        {!headless && sessionCount < 1 && <span style={{ color: "#999", fontSize: "12px", marginLeft: "8px" }}>Connect browser extension to execute</span>}
      </div>
    </div>
  );
}

function ApplicationList({ onSelect }) {
  const [apps, setApps] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [showCreate, setShowCreate] = useState(false);
  const [editingApp, setEditingApp] = useState(null);

  const loadApps = () => {
    setLoading(true);
    authFetch("/applications")
      .then((r) => r.json())
      .then((data) => { setApps(data.applications || []); setLoading(false); })
      .catch((e) => { if (!_signingOut) setError(`Failed to load: ${e.message}`); setLoading(false); });
  };

  useEffect(() => { loadApps(); }, []);

  const handleCreated = () => {
    setShowCreate(false);
    loadApps();
  };

  const handleDelete = async (e, appId, appName) => {
    e.stopPropagation();
    if (!confirm(`Delete "${appName}"? This will remove all test cases, runs, and documents.`)) return;
    try {
      const resp = await authFetch(`/applications/${appId}`, { method: "DELETE" });
      if (resp.ok) loadApps();
    } catch (err) { /* ignore */ }
  };

  const handleEditClick = (e, app) => {
    e.stopPropagation();
    setEditingApp(editingApp?.id === app.id ? null : app);
  };

  if (loading) return <div className="card"><p>Loading applications...</p></div>;
  if (error) return <div className="card" style={{ borderLeft: "3px solid #dc3545" }}><p style={{ color: "#dc3545" }}>{error}</p></div>;

  return (
    <>
      <div className="card">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <h2>Systems</h2>
          {!isDemo() && <button className="btn btn-primary" onClick={() => setShowCreate(!showCreate)}>
            {showCreate ? "Cancel" : "New System"}
          </button>}
        </div>
      </div>

      {showCreate && <CreateApplicationForm onCreated={handleCreated} onCancel={() => setShowCreate(false)} />}

      {apps.length === 0 && !showCreate && (
        <div className="card"><p style={{ color: "#999" }}>No systems yet. Create one to start testing.</p></div>
      )}

      {apps.map((app) => (
        <div key={app.id}>
          <div className="app-card" onClick={() => onSelect(app)}>
            <div style={{ display: "flex", alignItems: "center", gap: "12px" }}>
              <div style={{ flex: 1 }}>
                <div style={{ fontSize: "16px", fontWeight: 600, color: "#333" }}>{app.name}</div>
                {app.url && <div style={{ fontSize: "12px", color: "#0056b3", marginTop: "2px" }}>{app.url}</div>}
                {app.description && <div style={{ fontSize: "13px", color: "#999", marginTop: "4px" }}>{app.description}</div>}
                <div style={{ fontSize: "11px", color: "#aaa", marginTop: "4px", display: "flex", gap: "12px" }}>
                  {app.test_case_count != null && <span>{app.test_case_count} test case{app.test_case_count !== 1 ? "s" : ""}</span>}
                  {app.document_count != null && <span>{app.document_count} doc{app.document_count !== 1 ? "s" : ""}</span>}
                </div>
              </div>
              {!isDemo() && <div style={{ display: "flex", gap: "4px" }} onClick={(e) => e.stopPropagation()}>
                <button className="btn btn-secondary" style={{ padding: "2px 8px", fontSize: "11px" }} onClick={(e) => handleEditClick(e, app)}>Edit</button>
                <button className="btn btn-danger" style={{ padding: "2px 8px", fontSize: "11px" }} onClick={(e) => handleDelete(e, app.id, app.name)}>Delete</button>
              </div>}
              <span style={{ color: "#999", fontSize: "18px" }}>{"\u25B8"}</span>
            </div>
          </div>
          {editingApp?.id === app.id && (
            <EditApplicationForm app={app} onSaved={() => { setEditingApp(null); loadApps(); }} onCancel={() => setEditingApp(null)} />
          )}
        </div>
      ))}
    </>
  );
}

function EditApplicationForm({ app, onSaved, onCancel }) {
  const [name, setName] = useState(app.name);
  const [url, setUrl] = useState(app.url || "");
  const [description, setDescription] = useState(app.description || "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!name.trim()) return;
    setSaving(true);
    setError(null);
    try {
      const resp = await authFetch(`/applications/${app.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name.trim(), url: url.trim() || null, description: description.trim() || null }),
      });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      onSaved(data);
    } catch (e) {
      if (!_signingOut) setError(`Failed: ${e.message}`);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="card" style={{ borderLeft: "3px solid #0056b3" }}>
      <h2>Edit System</h2>
      <form onSubmit={handleSubmit}>
        <div style={{ marginBottom: "12px" }}>
          <label style={{ display: "block", fontSize: "13px", color: "#999", marginBottom: "4px" }}>Name *</label>
          <input className="step-edit" value={name} onChange={(e) => setName(e.target.value)} required />
        </div>
        <div style={{ marginBottom: "12px" }}>
          <label style={{ display: "block", fontSize: "13px", color: "#999", marginBottom: "4px" }}>URL</label>
          <input className="step-edit" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://..." />
        </div>
        <div style={{ marginBottom: "12px" }}>
          <label style={{ display: "block", fontSize: "13px", color: "#999", marginBottom: "4px" }}>Description</label>
          <textarea className="step-edit" value={description} onChange={(e) => setDescription(e.target.value)} rows={3} style={{ resize: "vertical" }} />
        </div>
        {error && <p style={{ color: "#dc3545", fontSize: "13px", marginBottom: "8px" }}>{error}</p>}
        <div className="actions">
          <button type="submit" className="btn btn-success" disabled={saving || !name.trim()}>{saving ? "Saving..." : "Save"}</button>
          <button type="button" className="btn btn-secondary" onClick={onCancel}>Cancel</button>
        </div>
      </form>
    </div>
  );
}

function CreateApplicationForm({ onCreated, onCancel }) {
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [description, setDescription] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!name.trim()) return;
    setSaving(true);
    setError(null);
    try {
      const resp = await authFetch("/applications", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name.trim(), url: url.trim() || null, description: description.trim() || null }),
      });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      onCreated(data);
    } catch (e) {
      if (!_signingOut) setError(`Failed: ${e.message}`);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="card">
      <h2>New System</h2>
      <form onSubmit={handleSubmit}>
        <div style={{ marginBottom: "12px" }}>
          <label style={{ display: "block", fontSize: "13px", color: "#999", marginBottom: "4px" }}>Name *</label>
          <input className="step-edit" value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. PKM System" required />
        </div>
        <div style={{ marginBottom: "12px" }}>
          <label style={{ display: "block", fontSize: "13px", color: "#999", marginBottom: "4px" }}>URL</label>
          <input className="step-edit" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://pkm.example.com" />
        </div>
        <div style={{ marginBottom: "12px" }}>
          <label style={{ display: "block", fontSize: "13px", color: "#999", marginBottom: "4px" }}>Description</label>
          <textarea className="step-edit" value={description} onChange={(e) => setDescription(e.target.value)} placeholder="What does this application do?" rows={3} style={{ resize: "vertical" }} />
        </div>
        {error && <p style={{ color: "#dc3545", fontSize: "13px", marginBottom: "8px" }}>{error}</p>}
        <div className="actions">
          <button type="submit" className="btn btn-success" disabled={saving || !name.trim()}>{saving ? "Creating..." : "Create"}</button>
          <button type="button" className="btn btn-secondary" onClick={onCancel}>Cancel</button>
        </div>
      </form>
    </div>
  );
}

// Browser rendering (guarded for test environment)
const _rootEl = typeof document !== 'undefined' && document.getElementById("root");
if (_rootEl) ReactDOM.createRoot(_rootEl).render(<ErrorBoundary><App /></ErrorBoundary>);

// Expose components for testing (in browser, top-level functions are already on window)
if (typeof globalThis !== 'undefined') {
  Object.assign(globalThis, { App, RunImage, runOutcome, ErrorBoundary, UnifiedStepView, ScriptEditorPanel, GeneratePanel, GapAnalysisPanel });
}
