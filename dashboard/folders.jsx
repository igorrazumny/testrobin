// REQ-606/609: test suites as one expandable tree, per-case suite-execution results, and the test case page.
// REQ-606 clause 5: a start refused because TestRobin's browser is held is a temporary condition, not an error.
function BusyNotice({ onRetry, disabled }) {
  return <div className="notice-busy" role="status">
    <strong>TestRobin's browser is busy with another test.</strong>
    <p>Nothing is wrong with this test, and it did not start. TestRobin runs one test at a time on this browser. You can start it again once the browser is free.</p>
    <button className="btn btn-secondary" disabled={disabled} onClick={onRetry}>Try again</button>
  </div>;
}

// REQ-610 clause 4: attempts are numbered when the user starts them, so a late answer never makes an older one newer
let attempts = 0;
const nextAttempt = () => ++attempts;

function stepText(step) { return step.description || step.user_text || step.intent || ""; }

// An unchanged line keeps its whole saved step, found by position (never by text alone, since steps can repeat);
// a rewritten line is a new step, without the old line's criterion. What cannot be told apart is refused, not guessed.
const AMBIGUOUS_EDIT = "Several test steps have the same text, so this edit is ambiguous. Change those lines one at a time, or reword them first.";
function mergeSteps(old, lines) {
  const texts = old.map(s => stepText(s).trim());
  let head = 0, tail = 0;
  while (head < old.length && head < lines.length && texts[head] === lines[head]) head += 1;
  while (tail < old.length - head && tail < lines.length - head && texts[old.length - 1 - tail] === lines[lines.length - 1 - tail]) tail += 1;
  const midOld = old.slice(head, old.length - tail), midTexts = texts.slice(head, old.length - tail), midNew = lines.slice(head, lines.length - tail);
  const kept = [...texts.slice(0, head), ...texts.slice(old.length - tail)];
  const differs = t => new Set(old.filter((s, i) => texts[i] === t).map(({ step_number, ...rest }) => JSON.stringify(rest))).size > 1;
  // adding or removing a step identical to kept ones: which one moved is unknowable, and matters only if their data differ
  if (midNew.length !== midOld.length && [...midTexts, ...midNew].some(t => kept.includes(t) && differs(t))) throw new Error(AMBIGUOUS_EDIT);
  const same = (list, t) => list.filter(x => x === t).length;
  const middle = midNew.map(line => {
    const found = same(midTexts, line);
    if ((found > 1 || (found === 1 && same(midNew, line) > 1)) && differs(line)) throw new Error(AMBIGUOUS_EDIT);
    return found ? midOld[midTexts.indexOf(line)] : { description: line };  // several found: the guard above proved them equal
  });
  return [...old.slice(0, head), ...middle, ...old.slice(old.length - tail)].map((s, i) => ({ ...s, step_number: i + 1 }));
}

async function readJson(request, url, opts) {
  const response = await request(url, opts);
  const data = await response.json();
  if (!response.ok || data.error) {
    throw Object.assign(new Error(data.error || data.detail || "The request failed."), { status: response.status });
  }
  return data;
}

// REQ-609 clause 5: one saved test case, run and edited as itself.
function TestCasePage({ caseId, request, demo, sessionCount, onRun, onSaved, autoRun, onAutoRan, onRefused }) {
  const [tc, setTc] = React.useState(null);
  const [title, setTitle] = React.useState("");
  const [text, setText] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState("");
  const [ownBrowser, setOwnBrowser] = React.useState(!!(autoRun && autoRun.own));
  const runNow = React.useRef(null), gone = React.useRef(false);
  React.useEffect(() => () => { gone.current = true; }, []);
  function show(data) {
    setTc(data); setTitle(data.title); setText((data.steps || []).map(stepText).join("\n"));
  }
  React.useEffect(() => {
    let cancelled = false;
    readJson(request, "/test-cases/" + caseId).then(d => { if (!cancelled) show(d); })
      .catch(e => { if (!cancelled) setError(String(e.message)); });
    return () => { cancelled = true; };
  }, [caseId]);
  React.useEffect(() => {  // REQ-610 clause 5: a row's Run, once, as Run test on this page
    if (tc && autoRun && runNow.current) { onAutoRan(); runNow.current(); }
  }, [tc]);
  if (!tc) return <div className="plain-surface">{error ? <p role="alert" style={{ color: "#b02a37" }}>{error}</p> : "Loading the test case..."}</div>;
  const saved = (tc.steps || []).map(stepText).join("\n");
  const dirty = title !== tc.title || text !== saved;
  const lines = text.split("\n").map(l => l.trim()).filter(Boolean);
  async function act(action, refused) {
    setBusy(true); setError("");
    try { await action(); } catch (e) { setError(String(e.message)); if (refused && e.status !== 409) refused(String(e.message)); } finally { setBusy(false); }
  }
  const save = () => act(async () => {
    const change = { title: title.trim() };
    if (text !== saved) {
      change.steps = mergeSteps(tc.steps || [], lines);
    }
    const data = await readJson(request, "/test-cases/" + caseId, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(change) });
    const fresh = await readJson(request, "/test-cases/" + caseId);
    show(fresh); onSaved(data);
  });
  const run = () => { const attempt = nextAttempt(); return act(async () => {
    const post = (url, value) => readJson(request, url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(value) });
    // the demo's guard answers its own compile from the stored script; a saved case is prepared as itself
    let ready;
    try {
      ready = demo ? await post("/test-cases/compile-text", { text: saved, title: tc.title, app_id: tc.app_id })
                   : await post("/test-cases/" + caseId + "/prepare", {});
      if (!demo && ready.version !== tc.version) throw Object.assign(new Error("This test case changed since it was opened. Review it and run it again."), { status: 409 });
    } catch (e) {
      if (e.status === 409) show(await readJson(request, "/test-cases/" + caseId));  // never mix one revision's steps with another's label
      throw e;
    }
    let session = "headless-" + Date.now();
    if (ownBrowser) {
      const sessions = (await readJson(request, "/sessions")).sessions || [];
      if (!sessions.length) throw new Error("No browser session connected. Open the extension and click Connect.");
      session = sessions[0].session_id;
    }
    if (gone.current) return;  // the user left while this was being prepared: it must not start behind their back
    onRun(tc.title, ready.steps, session, saved, !ownBrowser,
          { app_id: tc.app_id || "", test_case_id: tc.id, attempt, label: "System: " + tc.application_name + ", revision " + tc.version });
  }, reason => onRefused && onRefused(reason, attempt)); };
  runNow.current = (saved.trim() && !busy) ? run : null;
  const system = "System: " + tc.application_name + " · Revision " + (tc.version ?? "not recorded");
  return <div className="plain-surface" style={{ overflowWrap: "anywhere" }}>
    <h2 className="case-title-line">{tc.title}</h2>
    <p className="file-info" style={{ marginTop: 0, marginBottom: "14px" }}>{system}</p>
    {demo ? <ol className="case-steps">{(tc.steps || []).map((s, i) => <li key={i}>{stepText(s)}</li>)}</ol> : <>
      <input className="step-edit" aria-label="Test case title" maxLength={500} value={title} onChange={e => setTitle(e.target.value)} style={{ marginBottom: "8px" }} />
      <textarea className="step-edit" aria-label="Test steps" rows={Math.max(8, lines.length + 2)} value={text} onChange={e => setText(e.target.value)} placeholder="One test step per line" style={{ resize: "vertical", lineHeight: 1.5 }} />
    </>}
    {error && <p role="alert" style={{ color: "#b02a37", marginTop: "10px" }}>{error}</p>}
    <div className="actions" style={{ flexWrap: "wrap", alignItems: "center" }}>
      <button className="btn btn-primary" disabled={busy || dirty || !saved.trim() || (ownBrowser && sessionCount < 1)} onClick={run}>Run test</button>
      {!demo && <button className="btn btn-secondary" disabled={busy || !dirty || !title.trim()} onClick={save}>Save</button>}
      {!demo && dirty && <span className="file-info" style={{ marginTop: 0 }}>Save your changes to run this test case.</span>}
      {!demo && <label style={{ fontSize: "13px" }}><input type="checkbox" checked={ownBrowser} onChange={e => setOwnBrowser(e.target.checked)} /> Use my own browser (extension)</label>}
    </div>
  </div>;
}

// REQ-610: inline icons; the glyphs ▼ ▶ are gone.
const svg = (size, children, extra = {}) => <svg aria-hidden="true" width={size} height={size} viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" {...extra}>{children}</svg>;
const Chevron = ({ open }) => svg(16, <path d="M6 3.5 10.5 8 6 12.5" />, { className: "chevron" + (open ? " open" : "") });
const Play = ({ size }) => svg(size, <path d="M4 2.5v11l9-5.5z" fill="currentColor" stroke="none" />);
const Arrow = ({ size = 14 }) => svg(size, <path d="M3 8h10M9 4l4 4-4 4" />);
const CHIPS = () => ({  // built on use: React is a browser global, absent while the test setup loads this file
  passed: ["Passed", "passed", <path d="M3.5 8.5 6.5 11.5 12.5 4.5" />],
  failed: ["Failed", "failed", <path d="M4.5 4.5l7 7M11.5 4.5l-7 7" />],
  error: ["Error", "failed", <path d="M4.5 4.5l7 7M11.5 4.5l-7 7" />],
  running: ["Running", "running", <path d="M8 2.5a5.5 5.5 0 1 1-5.5 5.5" />],
  pending: ["Waiting", "not-run", <circle cx="8" cy="8" r="5.5" strokeDasharray="2.5 2.5" />],
  not_run: ["Not run", "not-run", <circle cx="8" cy="8" r="5.5" strokeDasharray="2.5 2.5" />],
  inconclusive: ["Unclear", "not-run", <circle cx="8" cy="8" r="5.5" strokeDasharray="2.5 2.5" />],
});
const RESULT_WORDS = { passed: "Passed", failed: "Failed", error: "Execution error", running: "Running", pending: "Waiting", not_run: "Not run", inconclusive: "Inconclusive" };
function StatusChip({ status }) {
  const chips = CHIPS(), [label, kind, icon] = chips[status] || chips.not_run;
  return <span className={"chip chip-" + kind}>{svg(14, icon, { className: kind === "running" ? "spin" : "" })}{label}</span>;
}
const seconds = r => r && r.started && r.finished ? ((r.finished - r.started) / 1000).toFixed(1) + " s" : "—";
function ago(r) {
  if (!r || !r.finished) return "—";
  const minutes = Math.floor((Date.now() - r.finished) / 60000);
  return minutes < 1 ? "just now" : minutes < 60 ? minutes + " min ago" : Math.floor(minutes / 60) + " h ago";
}

function FolderPanel({ request, report, demo, version, sessionless, caseResults, outcome, onOpenCase, onRunCase, onSystems }) {
  const [folders, setFolders] = React.useState([]);
  const [open, setOpen] = React.useState(() => new Set());
  const [openCases, setOpenCases] = React.useState(() => new Set());
  const [allSteps, setAllSteps] = React.useState(() => new Set());
  const [casesBy, setCasesBy] = React.useState({});
  const [loading, setLoading] = React.useState(true);
  const [busy, setBusy] = React.useState(false);
  const [busyFolder, setBusyFolder] = React.useState(null);
  const [error, setError] = React.useState("");
  const [form, setForm] = React.useState(null);  // { id } renames that suite; { parent } creates under it (null: at the top)
  const [name, setName] = React.useState("");
  const [newCase, setNewCase] = React.useState(null);  // { suite, title, app_id, systems }
  const [run, setRun] = React.useState(null);
  const [known, setKnown] = React.useState({});  // REQ-610 clause 4: what this visit's suite executions showed
  const [stored, setStored] = React.useState({});  // REQ-481 clause 8: each test case's newest stored run
  const alive = React.useRef(true);
  const wanted = React.useRef({});      // test case id -> the stored run the newest listing names for it (or null)
  const listed = React.useRef({});      // test case id -> the moment its newest listing was asked for
  const moment = React.useRef(0);       // this page's own order of events: no clock, so no clock can disagree
  const firstSeen = React.useRef({});   // run id -> the moment this visit first knew of that run
  React.useEffect(() => () => { alive.current = false; }, []);
  const [headless, setHeadless] = React.useState(true);
  const [sessions, setSessions] = React.useState([]);
  const [session, setSession] = React.useState("");
  const jobAttempts = React.useRef({});
  const remaining = React.useRef(null);  // the rest of a page-level Run all tests
  const labels = { pending: "Waiting", running: "Running", passed: "Passed", failed: "Failed",
    error: "Execution error", not_run: "Not run", inconclusive: "Inconclusive" };
  const byId = new Map(folders.map(f => [f.id, f]));
  const childrenOf = id => folders.filter(f => (f.parent_id || null) === id).sort((a,b) => a.name.localeCompare(b.name));
  function trailOf(folder) {
    const names = [], seen = new Set();
    while (folder && !seen.has(folder.id)) {
      seen.add(folder.id); names.unshift(folder.name); folder = byId.get(folder.parent_id);
    }
    return names;
  }
  const pathName = folder => trailOf(folder).join(" / ");
  const json = (url, opts) => readJson(request, url, opts);
  async function reload() {
    const data = await json("/folders");
    if (!Array.isArray(data.folders)) throw new Error("Test suites could not be loaded.");
    setFolders(data.folders);
    return data.folders;
  }
  const latestLoad = React.useRef({});
  async function loadCases(id) {
    const load = latestLoad.current[id] = (latestLoad.current[id] || 0) + 1;
    const asked = ++moment.current;               // when this listing was asked for, in the page's own order
    const data = await json("/folders/" + id + "/cases");
    if (latestLoad.current[id] !== load) return;  // a newer load started: this older answer may predate a move
    if (!Array.isArray(data.test_cases)) throw new Error("Test cases could not be loaded.");
    setCasesBy(by => ({ ...by, [id]: data.test_cases }));
    for (const tc of data.test_cases) {
      if ((listed.current[tc.id] || 0) > asked) continue;   // a listing asked for later already spoke for this case
      listed.current[tc.id] = asked;                   // from here on only this listing's reads count for this case,
      const before = wanted.current[tc.id];            // also when it names the same run as the one before it
      wanted.current[tc.id] = tc.latest_run || null;   // and only this run's answers
      if (before && before !== tc.latest_run) setStored(now => { const next = { ...now }; delete next[tc.id]; return next; });
      readStored(tc, asked);
    }
  }
  // REQ-481 clause 8: the newest stored run of a test case, worded by the report's own rules: the page's runOutcome
  // (dashboard/app.jsx, a global of the page), or `outcome` when given. A run that cannot be read or worded is said
  // to be unreadable, never shown as Not run. An answer, an error or a re-read counts only while the newest listing
  // still names this very run for the case, and only for the read that listing started: whatever belongs to an
  // older listing is dropped, also an older read of the same run and its re-reads (`current`).
  function readStored(tc, asked) {
    const id = tc.latest_run;
    if (!id) return;
    const current = () => alive.current && wanted.current[tc.id] === id && listed.current[tc.id] === asked;
    json("/runs/" + id, { headers: { "X-TestRobin-Background": "1" } }).then(d => {
      if (!current()) return;
      if (d.run_id !== id) throw new Error("not this run");
      const status = (outcome || globalThis.runOutcome)(d);
      setStored(now => ({ ...now, [tc.id]: { status, run_id: id, asked, started: d.started_at ? d.started_at * 1000 : null,
        finished: status !== "running" && d.finished_at ? d.finished_at * 1000 : null } }));
      if (status === "running") setTimeout(() => { if (current()) readStored(tc, asked); }, 5000);
    }).catch(() => {
      if (current()) setStored(now => ({ ...now, [tc.id]: { status: "inconclusive", run_id: id, asked,
        reason: "This test's latest result could not be read. Reload the page to try again." } }));
    });
  }
  React.useEffect(() => {  // note when this visit first knew of each of its runs, in the page's own order of events
    for (const entry of [...Object.values(known), ...Object.values(caseResults || {})])
      if (entry && entry.run_id && firstSeen.current[entry.run_id] === undefined) firstSeen.current[entry.run_id] = ++moment.current;
  });
  function toggle(id) {
    const opening = !open.has(id);
    setOpen(now => { const next = new Set(now); opening ? next.add(id) : next.delete(id); return next; });
    if (opening) { setError(""); loadCases(id).catch(e => setError(String(e.message))); }
  }
  function toggleCase(id) {
    setOpenCases(now => { const next = new Set(now); next.has(id) ? next.delete(id) : next.add(id); return next; });
  }
  async function refresh() {  // after a change: the tree, and what every open suite holds
    await reload();
    await Promise.all([...open].map(id => loadCases(id).catch(e => { if (e.status !== 404) throw e; })));
  }
  React.useEffect(() => {
    let cancelled = false;
    setLoading(true);
    reload().then(rows => {
      if (cancelled || !demo) return;  // REQ-609 clause 2: the demo's overview starts with its suites open
      const roots = rows.filter(f => !f.parent_id).map(f => f.id);
      setOpen(new Set(roots));
      return Promise.all(roots.map(loadCases));
    }).catch(e => { if (!cancelled) setError(String(e.message)); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, []);
  React.useEffect(() => {  // a test case was saved on its own page, or the user came back to the tree
    if (version) refresh().catch(e => setError(String(e.message)));
  }, [version]);
  React.useEffect(() => {
    if (headless || demo) return;
    let cancelled = false;
    json("/sessions").then(data => {
      if (!cancelled) {
        setSessions(data.sessions || []);
        setSession((data.sessions || [])[0]?.session_id || "");
      }
    }).catch(e => { if (!cancelled) setError(String(e.message)); });
    return () => { cancelled = true; };
  }, [headless, demo]);
  React.useEffect(() => {
    if (!run || run.status === "completed") return;
    let cancelled = false;
    let asked = 0, applied = 0;
    // REQ-594 clause 5: an automatic refresh marks itself, so it never keeps TestRobin awake
    const poll = (n = ++asked) => json("/folder-runs/" + run.id, { headers: { "X-TestRobin-Background": "1" } }).then(data => {
      if (!Array.isArray(data.cases)) throw new Error("The suite execution could not be read.");
      if (!cancelled && n > applied) { applied = n; setRun(data); }  // an older answer never overwrites a newer one
    }).catch(e => { if (!cancelled) setError(String(e.message)); });
    poll();
    const timer = setInterval(() => poll(), 500);
    return () => { cancelled = true; clearInterval(timer); };
  }, [run?.id, run?.status]);
  React.useEffect(() => {  // times come from this page's polling, so they are close to the run's, not its record
    if (!run) return;
    setKnown(now => {
      const next = { ...now };
      for (const c of run.cases || []) {
        const was = now[c.id]?.job === run.id ? now[c.id] : null;
        const done = !["pending", "running"].includes(c.status);
        next[c.id] = { job: run.id, status: c.status, run_id: c.run_id, reason: c.reason,
          order: jobAttempts.current[run.id], started: was?.started || (c.status === "running" ? Date.now() : null), finished: was?.finished || (done ? Date.now() : null) };
      }
      return next;
    });
  }, [run]);
  React.useEffect(() => {  // REQ-610 clause 5: the next top-level suite once this one has finished
    if (!run || run.status !== "completed" || !remaining.current) return;
    if (run.stop_requested || !remaining.current.length) { remaining.current = null; return; }
    startFolder(remaining.current.shift());
  }, [run?.id, run?.status]);
  async function perform(action) {
    setBusy(true); setError("");
    try { await action(); } catch (e) { setError(String(e.message)); }
    finally { setBusy(false); }
  }
  const body = value => ({ method: "POST", headers: { "Content-Type": "application/json" },
                           body: JSON.stringify(value) });
  function saveFolder(event) {
    event.preventDefault();
    perform(async () => {
      const opts = body({ name: name.trim(), parent_id: form.id ? undefined : form.parent });
      if (form.id) opts.method = "PUT";
      await json("/folders" + (form.id ? "/" + form.id : ""), opts);
      setForm(null); setName(""); await refresh();
    });
  }
  function removeFolder(folder) {
    if (!window.confirm("Remove this suite? Its test cases and subsuites will be kept.")) return;
    perform(async () => {
      await json("/folders/" + folder.id, { method: "DELETE" });
      setOpen(now => { const next = new Set(now); next.delete(folder.id); return next; });
      open.delete(folder.id);
      await refresh();
    });
  }
  function moveCase(tc, folderId) {
    perform(async () => {
      await json("/test-cases/" + tc.id + "/folder", { ...body({ folder_id: folderId }), method: "PUT" });
      await refresh();
    });
  }
  function startCreate(folder) {
    setNewCase({ suite: folder.id, title: "", app_id: "", systems: [] });
    json("/applications").then(data => {
      const systems = data.applications || [];
      setNewCase(c => c && c.suite === folder.id ? { ...c, systems, app_id: systems[0]?.id || "" } : c);
    }).catch(e => setError(String(e.message)));
  }
  function createCase(event, folder) {
    event.preventDefault();
    perform(async () => {
      const tc = await json("/folders/" + folder.id + "/cases", body({ title: newCase.title.trim(), app_id: newCase.app_id }));
      setNewCase(null); await refresh();
      onOpenCase(tc, trailOf(folder));
    });
  }
  function startFolder(id) {
    perform(async () => {
      setBusyFolder(null);
      const attempt = nextAttempt();
      try {
        const job = await json("/folders/" + id + "/run", body({ headless, session_id: headless ? "" : session }));
        jobAttempts.current[job.id] = attempt;
        setRun(job);
      } catch (e) {
        remaining.current = null;  // a refused start ends the sequence: nothing is queued or retried by itself
        if (e.status === 409) { setBusyFolder(id); return; }  // the browser is held: temporary, and the visitor decides when to retry
        throw e;
      }
    });
  }
  function runEverything() {
    const roots = childrenOf(null).filter(f => f.test_count);
    if (!roots.length) return;
    remaining.current = roots.slice(1).map(f => f.id);
    startFolder(roots[0].id);
  }
  function download(runId) {
    perform(async () => {
      const response = await report(runId);
      if (response.status === 202) throw new Error("The report is still being completed; try again in a minute.");
      if (!response.ok) throw new Error("The report could not be downloaded.");
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url; link.download = "testrobin_evidence_" + runId.slice(0, 8) + ".pdf";
      try { link.click(); } finally { setTimeout(() => URL.revokeObjectURL(url), 0); }
    });
  }
  const running = run && run.status !== "completed";
  const noBrowser = !headless && !session;
  const total = childrenOf(null).reduce((n, f) => n + (f.test_count || 0), 0);
  function resultOf(id) {  // the newest thing this visit knows about a test case
    const a = known[id], b = (caseResults || {})[id];
    const visit = !a ? b : !b ? a : (b.order || 0) > (a.order || 0) ? b : a, kept = stored[id];
    if (!visit || !kept) return visit || kept;
    if (!visit.run_id || visit.run_id === kept.run_id) return visit;   // still starting, or the same run seen live
    // REQ-481 clause 8: the newest run wins, wherever it was started. The listing names the newest run the server
    // knows; if it was asked for after this visit knew of its own run and names another, that other run is newer.
    const seen = firstSeen.current[visit.run_id];
    return seen !== undefined && seen < kept.asked ? kept : visit;
  }
  const nameForm = <form className="inline-form" onSubmit={saveFolder}>
    <input className="field" aria-label="Suite name" maxLength={255} value={name} onChange={e => setName(e.target.value)} autoFocus />
    <button className="btn-outline" disabled={busy || !name.trim()}>{form && form.id ? "Save name" : "Create suite"}</button>
    <button type="button" className="quiet" onClick={() => setForm(null)}>Cancel</button>
  </form>;
  function caseRow(tc, depth) {
    const expanded = openCases.has(tc.id), result = resultOf(tc.id), status = result ? result.status : "not_run";
    const finished = result && !["pending", "running"].includes(status);
    const steps = tc.steps || [], shown = allSteps.has(tc.id) ? steps : steps.slice(0, 8);
    const openCaseButton = <button className="btn-outline btn-28" onClick={() => onOpenCase(tc, trailOf(byId.get(tc.folder_id)))}>Open test case</button>;
    return <div key={tc.id} data-testid={"folder-case-" + tc.id}>
      <div className={"test-row" + (expanded ? " open" : "")} style={{ paddingLeft: 20 + depth * 16 }}>
        <button className="row-toggle" aria-expanded={expanded} aria-label={(expanded ? "Collapse " : "Expand ") + tc.title} onClick={() => toggleCase(tc.id)}>
          <span className="icon-slot"><Chevron open={expanded} /></span>
          <span className="row-title"><strong title={tc.title}>{tc.title}</strong><span className="meta">{tc.application_name}</span></span>
        </button>
        <div className="row-right">
          <span className="slot-chip"><StatusChip status={status} /></span>
          <span className="slot-time meta">{result && finished ? seconds(result) + " · " + ago(result) : "—"}</span>
          {result && result.run_id && finished && <button className="quiet report-link" disabled={busy} onClick={() => download(result.run_id)}>Report</button>}
          <button className="btn-outline btn-28" aria-label={"Run " + tc.title} disabled={busy || running || noBrowser} onClick={() => onRunCase(tc, trailOf(byId.get(tc.folder_id)), !headless)}><Play size={10} />Run</button>
        </div>
      </div>
      {expanded && <div className="detail-flat" style={{ paddingLeft: 56 + depth * 16, "--rail": (31 + depth * 16) + "px" }}>
        {result && (result.run_id || status === "running") ? <div className="summary-line">
          <div className="pairs">
            <span><span className="pair-label">Last result</span> <span className={"pair-value result-" + (status === "passed" ? "good" : status === "failed" || status === "error" ? "bad" : "none")}>{RESULT_WORDS[status] || status}</span></span>
            <span><span className="pair-label">Duration</span> <span className="pair-value">{seconds(result)}</span></span>
            <span><span className="pair-label">Last run</span> <span className="pair-value">{ago(result)}</span></span>
            <span><span className="pair-label">Evidence</span> <span className="pair-value">{finished ? "Available" : "—"}</span></span>
          </div>
          <div className="summary-actions">
            {openCaseButton}
            {finished && <button className="btn-outline btn-28" disabled={busy} onClick={() => download(result.run_id)}>Evidence report<Arrow size={12} /></button>}
          </div>
        </div> : <div className="summary-line"><span className="meta">Not run yet — run the test to collect a result and evidence.</span><div className="summary-actions">{openCaseButton}</div></div>}
        {result && result.reason && <p className="meta reason">{result.reason}</p>}
        <div className="steps-block">
          <span className="eyebrow">{"Steps \u00B7 " + steps.length}</span>
          <ol className="flat-steps">
            {shown.map((s,i) => <li key={i}><span className="step-no">{i + 1}</span><span>{stepText(s) || "No instruction recorded"}</span></li>)}
          </ol>
          {shown.length < steps.length && <button className="quiet" onClick={() => setAllSteps(now => new Set(now).add(tc.id))}>{"Show all " + steps.length + " steps"}</button>}
        </div>
        {!demo && <label className="meta move-to">Move to <select className="field-inline" aria-label={"Move " + tc.title + " to suite"} value={tc.folder_id}
          disabled={busy} onChange={e => moveCase(tc, e.target.value)}>
          {folders.map(f => <option key={f.id} value={f.id}>{pathName(f)}</option>)}
        </select></label>}
      </div>}
    </div>;
  }
  function folderNode(folder, seen, depth) {
    if (seen.has(folder.id)) return null;  // the server refuses cycles; a tree must still never loop on one
    const path = new Set(seen).add(folder.id), expanded = open.has(folder.id), cases = casesBy[folder.id];
    const count = folder.test_count || 0;
    return <div key={folder.id}>
      <div className="group-row" style={{ paddingLeft: 16 + depth * 16 }}>
        <button className="group-toggle" aria-expanded={expanded} onClick={() => toggle(folder.id)}>
          <Chevron open={expanded} />
          <span className="section-label">{folder.name}</span>
          <span className="pill">{count}</span>
        </button>
        <button className="ghost btn-28" aria-label={"Run all tests in " + folder.name} disabled={busy || running || !count || noBrowser} onClick={() => startFolder(folder.id)}><Play size={10} />Run all</button>
      </div>
      {busyFolder === folder.id && <div className="group-note"><BusyNotice disabled={busy || running} onRetry={() => startFolder(folder.id)} /></div>}
      {expanded && <>
        {!demo && <div className="link-row group-note" style={{ paddingLeft: 20 + depth * 16 }}>
          <button className="quiet" disabled={busy} onClick={() => startCreate(folder)}>New test case</button>
          <button className="quiet" disabled={busy} onClick={() => { setName(""); setForm({ parent: folder.id }); }}>New subsuite</button>
          <button className="quiet" disabled={busy} onClick={() => { setName(folder.name); setForm({ id: folder.id }); }}>Rename suite</button>
          <button className="quiet danger" disabled={busy} onClick={() => removeFolder(folder)}>Remove suite</button>
        </div>}
        {form && !demo && (form.id === folder.id || form.parent === folder.id) && <div className="group-note">{nameForm}</div>}
        {newCase && newCase.suite === folder.id && <div className="group-note"><form className="inline-form" onSubmit={e => createCase(e, folder)}>
          <input className="field" aria-label="Test case title" maxLength={500} value={newCase.title} onChange={e => setNewCase({ ...newCase, title: e.target.value })} autoFocus />
          <select className="field-select" aria-label="System" value={newCase.app_id} onChange={e => setNewCase({ ...newCase, app_id: e.target.value })}>
            {!newCase.systems.length && <option value="">Create a system first</option>}
            {newCase.systems.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select>
          <button className="btn-outline" disabled={busy || !newCase.title.trim() || !newCase.app_id}>Create test case</button>
          <button type="button" className="quiet" onClick={() => setNewCase(null)}>Cancel</button>
        </form></div>}
        {childrenOf(folder.id).map(child => folderNode(child, path, depth + 1))}
        {cases === undefined && <p className="meta group-note">Loading test cases...</p>}
        {cases && cases.length === 0 && childrenOf(folder.id).length === 0 && <p className="meta group-note">This suite is empty.</p>}
        {(cases || []).map(tc => caseRow(tc, depth))}
      </>}
    </div>;
  }
  return <div className="suites" style={{ overflowWrap: "anywhere" }}>
    <div className="title-row">
      <div>
        <h1 className="page-title">Test suites</h1>
        <p className="subtitle">
          {demo ? "Ready-made tests to run and inspect. Each test has its own result and evidence report."
            : "Group tests across systems. Running a suite includes its subsuites, one test case at a time."}
        </p>
      </div>
      <button className="run-primary" disabled={busy || running || !total || noBrowser} onClick={runEverything}><Play size={12} />Run all tests<span className="pill-on">{total}</span></button>
    </div>
    {!demo && <div className="link-row tools">
      <button className="quiet" disabled={busy} onClick={() => { setName(""); setForm({ parent: null }); }}>New suite</button>
      <button className="quiet" data-testid="systems-link" onClick={onSystems}>Systems</button>
      <label className="meta"><input type="checkbox" checked={!headless} onChange={e => setHeadless(!e.target.checked)} /> Use my own browser (extension)</label>
      {!headless && <select className="field-select" aria-label="Browser session" value={session} onChange={e => setSession(e.target.value)}>
        {!sessions.length && <option value="">Connect a browser first</option>}
        {sessions.map(s => <option key={s.session_id} value={s.session_id}>{s.session_id}</option>)}
      </select>}
    </div>}
    {form && !demo && form.parent === null && nameForm}
    {error && <p role="alert" className="page-error">{error}</p>}
    <div className="test-list">
      {loading ? <p className="meta group-note">Loading test suites...</p> : childrenOf(null).map(f => folderNode(f, new Set(), 0))}
    </div>
    {run && <div className="run-record" aria-label="Execution record">
      <h2 className="record-title">{run.status === "completed" ? "Suite execution completed" : "Suite execution in progress"}</h2>
      <p className="meta">Selection fixed at start; each result belongs to its own test case and revision.</p>
      {running && <button className="quiet danger" disabled={busy || run.stop_requested}
        onClick={() => perform(async () => {
          remaining.current = null;  // REQ-610 clause 6: stopping stops the remaining suites
          await json("/folder-runs/" + run.id + "/stop", { method: "POST" });
          setRun(r => ({ ...r, stop_requested: true }));
        })}>{run.stop_requested ? "Stopping..." : "Stop suite execution"}</button>}
      {run.cases.length === 0 && <p>No test cases were selected; nothing was run.</p>}
      {run.cases.map((c,i) => <div key={c.id} className="result-row">
        <strong>{i + 1}. {c.title}</strong><span className="meta"> {c.application_name}, revision {c.version ?? "not recorded"}</span>
        <p className={"stat-value result-" + (c.status === "passed" ? "good" : c.status === "failed" || c.status === "error" ? "bad" : "none")}>{labels[c.status] || c.status}</p>
        {c.reason && <p className="meta">{c.reason}</p>}
        {c.run_id && !["pending","running"].includes(c.status) &&
          <button className="quiet" disabled={busy} onClick={() => download(c.run_id)}>Download evidence report</button>}
      </div>)}
    </div>}
  </div>;
}
if (typeof globalThis !== "undefined") Object.assign(globalThis, { FolderPanel, BusyNotice, TestCasePage });
