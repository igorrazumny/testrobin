// REQ-606/609: test suites as one expandable tree, per-case suite-execution results, and the test case page.
// REQ-606 clause 5: a start refused because TestRobin's browser is held is a temporary condition, not an error.
function BusyNotice({ onRetry, disabled }) {
  return <div className="notice-busy" role="status">
    <strong>TestRobin's browser is busy with another test.</strong>
    <p>Nothing is wrong with this test, and it did not start. TestRobin runs one test at a time on this browser. You can start it again once the browser is free.</p>
    <button className="btn btn-secondary" disabled={disabled} onClick={onRetry}>Try again</button>
  </div>;
}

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
function TestCasePage({ caseId, request, demo, sessionCount, onRun, onSaved }) {
  const [tc, setTc] = React.useState(null);
  const [title, setTitle] = React.useState("");
  const [text, setText] = React.useState("");
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState("");
  const [ownBrowser, setOwnBrowser] = React.useState(false);
  function show(data) {
    setTc(data); setTitle(data.title); setText((data.steps || []).map(stepText).join("\n"));
  }
  React.useEffect(() => {
    let cancelled = false;
    readJson(request, "/test-cases/" + caseId).then(d => { if (!cancelled) show(d); })
      .catch(e => { if (!cancelled) setError(String(e.message)); });
    return () => { cancelled = true; };
  }, [caseId]);
  if (!tc) return <div className="plain-surface">{error ? <p role="alert" style={{ color: "#b02a37" }}>{error}</p> : "Loading the test case..."}</div>;
  const saved = (tc.steps || []).map(stepText).join("\n");
  const dirty = title !== tc.title || text !== saved;
  const lines = text.split("\n").map(l => l.trim()).filter(Boolean);
  async function act(action) {
    setBusy(true); setError("");
    try { await action(); } catch (e) { setError(String(e.message)); } finally { setBusy(false); }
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
  const run = () => act(async () => {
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
    onRun(tc.title, ready.steps, session, saved, !ownBrowser,
          { app_id: tc.app_id || "", test_case_id: tc.id, label: "System: " + tc.application_name + ", revision " + tc.version });
  });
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

function FolderPanel({ request, report, demo, version, onOpenCase, onSystems }) {
  const [folders, setFolders] = React.useState([]);
  const [open, setOpen] = React.useState(() => new Set());
  const [casesBy, setCasesBy] = React.useState({});
  const [loading, setLoading] = React.useState(true);
  const [busy, setBusy] = React.useState(false);
  const [busyFolder, setBusyFolder] = React.useState(null);
  const [error, setError] = React.useState("");
  const [form, setForm] = React.useState(null);  // { id } renames that suite; { parent } creates under it (null: at the top)
  const [name, setName] = React.useState("");
  const [newCase, setNewCase] = React.useState(null);  // { suite, title, app_id, systems }
  const [run, setRun] = React.useState(null);
  const [headless, setHeadless] = React.useState(true);
  const [sessions, setSessions] = React.useState([]);
  const [session, setSession] = React.useState("");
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
    const data = await json("/folders/" + id + "/cases");
    if (latestLoad.current[id] !== load) return;  // a newer load started: this older answer may predate a move
    if (!Array.isArray(data.test_cases)) throw new Error("Test cases could not be loaded.");
    setCasesBy(by => ({ ...by, [id]: data.test_cases }));
  }
  function toggle(id) {
    const opening = !open.has(id);
    setOpen(now => { const next = new Set(now); opening ? next.add(id) : next.delete(id); return next; });
    if (opening) { setError(""); loadCases(id).catch(e => setError(String(e.message))); }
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
  React.useEffect(() => {  // a test case was saved on its own page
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
    const poll = () => json("/folder-runs/" + run.id).then(data => {
      if (!Array.isArray(data.cases)) throw new Error("The suite execution could not be read.");
      if (!cancelled) setRun(data);
    }).catch(e => { if (!cancelled) setError(String(e.message)); });
    poll();
    const timer = setInterval(poll, 500);
    return () => { cancelled = true; clearInterval(timer); };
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
      try {
        setRun(await json("/folders/" + id + "/run", body({ headless, session_id: headless ? "" : session })));
      } catch (e) {
        if (e.status === 409) { setBusyFolder(id); return; }  // the browser is held: temporary, and the visitor decides when to retry
        throw e;
      }
    });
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
  const nameForm = <form onSubmit={saveFolder} style={{ margin: "8px 0", display: "flex", gap: "8px", flexWrap: "wrap" }}>
    <input className="step-edit" style={{ flex: "1 1 200px", minWidth: 0 }} aria-label="Suite name" maxLength={255} value={name} onChange={e => setName(e.target.value)} autoFocus />
    <button className="btn btn-primary" disabled={busy || !name.trim()}>{form && form.id ? "Save name" : "Create suite"}</button>
    <button type="button" className="link-action" onClick={() => setForm(null)}>Cancel</button>
  </form>;
  function caseRow(tc) {
    return <details key={tc.id} className="case-row" data-testid={"folder-case-" + tc.id}>
      <summary><strong>{tc.title}</strong><span className="file-info"> — {tc.application_name}</span></summary>
      <ol className="case-steps">
        {(tc.steps || []).map((s,i) => <li key={i}>{stepText(s) || "No instruction recorded"}</li>)}
      </ol>
      <div className="link-row" style={{ paddingLeft: "28px" }}>
        <button className="link-action" onClick={() => onOpenCase(tc, trailOf(byId.get(tc.folder_id)))}>Open test case</button>
        {!demo && <label style={{ fontSize: "13px", color: "#666", maxWidth: "100%" }}>Move to <select style={{ border: "none", background: "none", font: "inherit", color: "#0056b3", maxWidth: "100%" }} aria-label={"Move " + tc.title + " to suite"} value={tc.folder_id}
          disabled={busy} onChange={e => moveCase(tc, e.target.value)}>
          {folders.map(f => <option key={f.id} value={f.id}>{pathName(f)}</option>)}
        </select></label>}
      </div>
    </details>;
  }
  function folderNode(folder, seen) {
    if (seen.has(folder.id)) return null;  // the server refuses cycles; a tree must still never loop on one
    const path = new Set(seen).add(folder.id), expanded = open.has(folder.id), cases = casesBy[folder.id];
    const count = folder.test_count || 0;
    return <div key={folder.id}>
      <div className="suite-row">
        <button className="suite-toggle" aria-expanded={expanded} onClick={() => toggle(folder.id)}>
          <span aria-hidden="true" className="chevron">{expanded ? "▼" : "▶"}</span>
          <span>{folder.name}</span>
        </button>
        <button className="link-action" disabled={busy || running || !count || (!headless && !session)} onClick={() => startFolder(folder.id)}>{"Run all tests (" + count + ")"}</button>
      </div>
      {busyFolder === folder.id && <BusyNotice disabled={busy || running} onRetry={() => startFolder(folder.id)} />}
      {expanded && <div className="suite-children">
        {!demo && <div className="link-row">
          <button className="link-action" disabled={busy} onClick={() => startCreate(folder)}>New test case</button>
          <button className="link-action" disabled={busy} onClick={() => { setName(""); setForm({ parent: folder.id }); }}>New subsuite</button>
          <button className="link-action" disabled={busy} onClick={() => { setName(folder.name); setForm({ id: folder.id }); }}>Rename suite</button>
          <button className="link-action danger" disabled={busy} onClick={() => removeFolder(folder)}>Remove suite</button>
        </div>}
        {form && !demo && (form.id === folder.id || form.parent === folder.id) && nameForm}
        {newCase && newCase.suite === folder.id && <form onSubmit={e => createCase(e, folder)} style={{ margin: "8px 0", display: "flex", gap: "8px", flexWrap: "wrap", alignItems: "center" }}>
          <input className="step-edit" style={{ flex: "1 1 200px", minWidth: 0, width: "auto" }} aria-label="Test case title" maxLength={500} value={newCase.title} onChange={e => setNewCase({ ...newCase, title: e.target.value })} autoFocus />
          <select aria-label="System" value={newCase.app_id} onChange={e => setNewCase({ ...newCase, app_id: e.target.value })}>
            {!newCase.systems.length && <option value="">Create a system first</option>}
            {newCase.systems.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
          </select>
          <button className="btn btn-primary" disabled={busy || !newCase.title.trim() || !newCase.app_id}>Create test case</button>
          <button type="button" className="link-action" onClick={() => setNewCase(null)}>Cancel</button>
        </form>}
        {childrenOf(folder.id).map(child => folderNode(child, path))}
        {cases === undefined && <p className="file-info">Loading test cases...</p>}
        {cases && cases.length === 0 && childrenOf(folder.id).length === 0 && <p className="file-info">This suite is empty.</p>}
        {(cases || []).map(caseRow)}
      </div>}
    </div>;
  }
  return <div style={{ overflowWrap: "anywhere" }}>
    <div className="plain-surface">
      <div className="tree-head">
        <h2>Test suites</h2>
        {!demo && <div className="link-row" style={{ margin: 0 }}>
          <button className="link-action" disabled={busy} onClick={() => { setName(""); setForm({ parent: null }); }}>New suite</button>
          <button className="link-action" onClick={onSystems}>Systems</button>
        </div>}
      </div>
      <p className="file-info" style={{ marginTop: 0, marginBottom: "12px" }}>
        {demo ? "Ready-made tests to run and inspect. Each test has its own result and evidence report."
          : "Group tests across systems. Running a suite includes its subsuites, one test case at a time."}
      </p>
      {!demo && <div className="link-row">
        <label style={{ fontSize: "13px" }}><input type="checkbox" checked={!headless} onChange={e => setHeadless(!e.target.checked)} /> Use my own browser (extension)</label>
        {!headless && <select aria-label="Browser session" value={session} onChange={e => setSession(e.target.value)}>
          {!sessions.length && <option value="">Connect a browser first</option>}
          {sessions.map(s => <option key={s.session_id} value={s.session_id}>{s.session_id}</option>)}
        </select>}
      </div>}
      {form && !demo && form.parent === null && nameForm}
      {error && <p role="alert" style={{ color: "#b02a37", marginTop: "10px" }}>{error}</p>}
      {loading ? <p className="file-info">Loading test suites...</p> : childrenOf(null).map(f => folderNode(f, new Set()))}
    </div>
    {run && <div className="plain-surface" aria-label="Execution record">
      <h2>{run.status === "completed" ? "Suite execution completed" : "Suite execution in progress"}</h2>
      <p className="file-info" style={{ marginTop: 0 }}>Selection fixed at start; each result belongs to its own test case and revision.</p>
      {running && <button className="link-action danger" disabled={busy || run.stop_requested}
        onClick={() => perform(async () => {
          await json("/folder-runs/" + run.id + "/stop", { method: "POST" });
          setRun(r => ({ ...r, stop_requested: true }));
        })}>{run.stop_requested ? "Stopping..." : "Stop suite execution"}</button>}
      {run.cases.length === 0 && <p>No test cases were selected; nothing was run.</p>}
      {run.cases.map((c,i) => <div key={c.id} className="result-row">
        <strong>{i + 1}. {c.title}</strong><span className="file-info"> — {c.application_name}, revision {c.version ?? "not recorded"}</span>
        <p style={{ marginTop: "4px", color: c.status === "passed" ? "#198754" : c.status === "failed" || c.status === "error" ? "#b02a37" : "#666" }}>{labels[c.status] || c.status}</p>
        {c.reason && <p className="file-info" style={{ marginTop: 0 }}>{c.reason}</p>}
        {c.run_id && !["pending","running"].includes(c.status) &&
          <button className="link-action" disabled={busy} onClick={() => download(c.run_id)}>Download evidence report</button>}
      </div>)}
    </div>}
  </div>;
}
if (typeof globalThis !== "undefined") Object.assign(globalThis, { FolderPanel, BusyNotice, TestCasePage });
