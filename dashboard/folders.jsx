// REQ-606: organization-owned folders as one expandable tree, and per-case folder-run results.
// REQ-606 clause 5: a start refused because TestRobin's browser is held is a temporary condition, not an error.
function BusyNotice({ onRetry, disabled }) {
  return <div className="notice-busy" role="status">
    <strong>TestRobin's browser is busy with another test.</strong>
    <p>Nothing is wrong with this test, and it did not start. TestRobin runs one test at a time on this browser. You can start it again once the browser is free.</p>
    <button className="btn btn-secondary" disabled={disabled} onClick={onRetry}>Try again</button>
  </div>;
}

function FolderPanel({ request, report, demo, onOpenApplication }) {
  const [folders, setFolders] = React.useState([]);
  const [open, setOpen] = React.useState(() => new Set());
  const [casesBy, setCasesBy] = React.useState({});
  const [loading, setLoading] = React.useState(true);
  const [busy, setBusy] = React.useState(false);
  const [busyFolder, setBusyFolder] = React.useState(null);
  const [error, setError] = React.useState("");
  const [form, setForm] = React.useState(null);  // { id } renames that folder; { parent } creates under it (null: at the top)
  const [name, setName] = React.useState("");
  const [run, setRun] = React.useState(null);
  const [headless, setHeadless] = React.useState(true);
  const [sessions, setSessions] = React.useState([]);
  const [session, setSession] = React.useState("");
  const labels = { pending: "Waiting", running: "Running", passed: "Passed", failed: "Failed",
    error: "Execution error", not_run: "Not run", inconclusive: "Inconclusive" };
  const byId = new Map(folders.map(f => [f.id, f]));
  const childrenOf = id => folders.filter(f => (f.parent_id || null) === id).sort((a,b) => a.name.localeCompare(b.name));
  function pathName(folder) {
    const names = [], seen = new Set();
    while (folder && !seen.has(folder.id)) {
      seen.add(folder.id); names.unshift(folder.name); folder = byId.get(folder.parent_id);
    }
    return names.join(" / ");
  }
  async function json(url, opts) {
    const response = await request(url, opts);
    const data = await response.json();
    if (!response.ok || data.error) {
      throw Object.assign(new Error(data.error || data.detail || "The request failed."), { status: response.status });
    }
    return data;
  }
  async function reload() {
    const data = await json("/folders");
    if (!Array.isArray(data.folders)) throw new Error("Folders could not be loaded.");
    setFolders(data.folders);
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
  async function refresh() {  // after a change: the tree, and what every open folder holds
    await reload();
    await Promise.all([...open].map(id => loadCases(id).catch(e => { if (e.status !== 404) throw e; })));
  }
  React.useEffect(() => {
    let cancelled = false;
    setLoading(true);
    reload().catch(e => { if (!cancelled) setError(String(e.message)); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, []);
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
      if (!Array.isArray(data.cases)) throw new Error("The folder run could not be read.");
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
    if (!window.confirm("Remove this folder? Its cases and subfolders will be kept.")) return;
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
  const nameForm = <form onSubmit={saveFolder} style={{ margin: "10px 0", display: "flex", gap: "8px", flexWrap: "wrap" }}>
    <input className="step-edit" style={{ flex: "1 1 200px", minWidth: 0 }} aria-label="Folder name" maxLength={255} value={name} onChange={e => setName(e.target.value)} autoFocus />
    <button className="btn btn-primary" disabled={busy || !name.trim()}>{form && form.id ? "Save name" : "Create folder"}</button>
    <button type="button" className="btn btn-secondary" onClick={() => setForm(null)}>Cancel</button>
  </form>;
  function caseCard(tc) {
    return <details key={tc.id} className="app-card case-card" data-testid={"folder-case-" + tc.id}>
      <summary><strong>{tc.title}</strong><span className="file-info"> — {tc.application_name}</span></summary>
      <ol className="case-steps">
        {(tc.steps || []).map((s,i) => <li key={i}>{s.description || s.user_text || s.intent || "No instruction recorded"}</li>)}
      </ol>
      <div className="actions" style={{ flexWrap: "wrap" }}>
        {tc.app_id && <button className="btn btn-secondary" onClick={() => onOpenApplication(tc.app_id)}>Open application</button>}
        {!demo && <label style={{ display: "flex", alignItems: "center", gap: "6px", maxWidth: "100%" }}>Move to <select style={{ padding: "5px", border: "1px solid #ccc", borderRadius: "4px", font: "inherit", maxWidth: "100%" }} aria-label={"Move " + tc.title + " to folder"} value={tc.folder_id}
          disabled={busy} onChange={e => moveCase(tc, e.target.value)}>
          {folders.map(f => <option key={f.id} value={f.id}>{pathName(f)}</option>)}
        </select></label>}
      </div>
    </details>;
  }
  function folderNode(folder, seen) {
    if (seen.has(folder.id)) return null;  // the server refuses cycles; a tree must still never loop on one
    const path = new Set(seen).add(folder.id), expanded = open.has(folder.id), cases = casesBy[folder.id];
    return <div key={folder.id}>
      <button className="folder-row" aria-expanded={expanded} onClick={() => toggle(folder.id)}>
        <span aria-hidden="true" className="folder-chevron">{expanded ? "▾" : "▸"}</span>
        <strong>{folder.name}</strong>
      </button>
      {expanded && <div className="folder-children">
        <div className="actions" style={{ flexWrap: "wrap", margin: "0 0 10px" }}>
          <button className="btn btn-primary" disabled={busy || running || (!headless && !session)} onClick={() => startFolder(folder.id)}>Run folder</button>
          {!demo && <>
            <button className="btn btn-secondary" disabled={busy} onClick={() => { setName(""); setForm({ parent: folder.id }); }}>New subfolder</button>
            <button className="btn btn-secondary" disabled={busy} onClick={() => { setName(folder.name); setForm({ id: folder.id }); }}>Rename folder</button>
            <button className="btn btn-danger" disabled={busy} onClick={() => removeFolder(folder)}>Remove folder</button>
          </>}
        </div>
        {busyFolder === folder.id && <BusyNotice disabled={busy || running} onRetry={() => startFolder(folder.id)} />}
        {form && !demo && (form.id === folder.id || form.parent === folder.id) && nameForm}
        {childrenOf(folder.id).map(child => folderNode(child, path))}
        {cases === undefined && <p className="file-info">Loading test cases...</p>}
        {cases && cases.length === 0 && childrenOf(folder.id).length === 0 && <p className="file-info">This folder is empty.</p>}
        {(cases || []).map(caseCard)}
      </div>}
    </div>;
  }
  return <div style={{ overflowWrap: "anywhere" }}>
    <div className="card">
      <h2>Test folders</h2>
      <p className="file-info">
        {demo ? "Ready-made tests to run and inspect. Each test has its own result and evidence report."
          : "Group tests across applications. Running a folder includes its subfolders, one case at a time."}
      </p>
      {!demo && <div className="actions" style={{ flexWrap: "wrap", alignItems: "center" }}>
        <button className="btn btn-secondary" disabled={busy} onClick={() => { setName(""); setForm({ parent: null }); }}>New folder</button>
        <label><input type="checkbox" checked={!headless} onChange={e => setHeadless(!e.target.checked)} /> Use my own browser (extension)</label>
        {!headless && <select aria-label="Browser session" value={session} onChange={e => setSession(e.target.value)}>
          {!sessions.length && <option value="">Connect a browser first</option>}
          {sessions.map(s => <option key={s.session_id} value={s.session_id}>{s.session_id}</option>)}
        </select>}
      </div>}
      {form && !demo && form.parent === null && nameForm}
      {error && <p role="alert" style={{ color: "#b02a37", marginTop: "10px" }}>{error}</p>}
    </div>
    {run && <div className="card" aria-label="Folder run results">
      <h2>{run.status === "completed" ? "Folder run completed" : "Folder run in progress"}</h2>
      <p className="file-info">Selection fixed at start; each result belongs to its own case.</p>
      {running && <button className="btn btn-danger" disabled={busy || run.stop_requested}
        onClick={() => perform(async () => {
          await json("/folder-runs/" + run.id + "/stop", { method: "POST" });
          setRun(r => ({ ...r, stop_requested: true }));
        })}>{run.stop_requested ? "Stopping..." : "Stop folder run"}</button>}
      {run.cases.length === 0 && <p>No cases were selected; nothing was run.</p>}
      {run.cases.map((c,i) => <div key={c.id} className="app-card" style={{ cursor: "default" }}>
        <strong>{i + 1}. {c.title}</strong><span className="file-info"> — {c.application_name}, revision {c.version ?? "not recorded"}</span>
        <p style={{ marginTop: "6px", color: c.status === "passed" ? "#198754" : c.status === "failed" || c.status === "error" ? "#b02a37" : "#666" }}>{labels[c.status] || c.status}</p>
        {c.reason && <p className="file-info">{c.reason}</p>}
        {c.run_id && !["pending","running"].includes(c.status) &&
          <button className="btn btn-secondary" disabled={busy} onClick={() => download(c.run_id)}>Download case report</button>}
      </div>)}
    </div>}
    {loading && <div className="card">Loading folders...</div>}
    {!loading && <div className="card">{childrenOf(null).map(f => folderNode(f, new Set()))}</div>}
  </div>;
}
if (typeof globalThis !== "undefined") Object.assign(globalThis, { FolderPanel, BusyNotice });
