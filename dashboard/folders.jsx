// REQ-606: organization-owned folders and per-case folder-run results.
function FolderPanel({ request, report, demo, onOpenApplication }) {
  const [folders, setFolders] = React.useState([]);
  const [selected, setSelected] = React.useState(null);
  const [cases, setCases] = React.useState([]);
  const [loading, setLoading] = React.useState(true);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState("");
  const [form, setForm] = React.useState(null);
  const [name, setName] = React.useState("");
  const [run, setRun] = React.useState(null);
  const [headless, setHeadless] = React.useState(true);
  const [sessions, setSessions] = React.useState([]);
  const [session, setSession] = React.useState("");
  const current = folders.find(f => f.id === selected);
  const labels = { pending: "Waiting", running: "Running", passed: "Passed", failed: "Failed",
    error: "Execution error", not_run: "Not run", inconclusive: "Inconclusive" };
  const byId = new Map(folders.map(f => [f.id, f]));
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
    if (!response.ok || data.error) throw new Error(data.error || data.detail || "The request failed.");
    return data;
  }
  async function reload() {
    const data = await json("/folders");
    if (!Array.isArray(data.folders)) throw new Error("Folders could not be loaded.");
    setFolders(data.folders);
  }
  function select(id) { setCases([]); setSelected(id); setForm(null); setError(""); }
  React.useEffect(() => {
    let cancelled = false;
    setLoading(true);
    reload().catch(e => { if (!cancelled) setError(String(e.message)); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, []);
  React.useEffect(() => {
    if (!selected) { setCases([]); return; }
    let cancelled = false;
    setLoading(true);
    json("/folders/" + selected + "/cases").then(data => {
      if (!Array.isArray(data.test_cases)) throw new Error("Test cases could not be loaded.");
      if (!cancelled) setCases(data.test_cases);
    }).catch(e => { if (!cancelled) setError(String(e.message)); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [selected, folders]);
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
      const opts = body({ name: name.trim(), parent_id: form.id ? undefined : selected });
      if (form.id) opts.method = "PUT";
      await json("/folders" + (form.id ? "/" + form.id : ""), opts);
      setForm(null); setName(""); await reload();
    });
  }
  function removeFolder() {
    if (!window.confirm("Remove this folder? Its cases and subfolders will be kept.")) return;
    perform(async () => {
      await json("/folders/" + selected, { method: "DELETE" });
      select(current.parent_id); await reload();
    });
  }
  function moveCase(tc, folderId) {
    perform(async () => {
      await json("/test-cases/" + tc.id + "/folder", { ...body({ folder_id: folderId }), method: "PUT" });
      await reload();
    });
  }
  function startFolder() {
    perform(async () => {
      setRun(await json("/folders/" + selected + "/run", body({ headless, session_id: headless ? "" : session })));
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
  return <div style={{ overflowWrap: "anywhere" }}>
    <div className="card">
      <h2>Test folders</h2>
      <div style={{ display: "flex", gap: "8px", flexWrap: "wrap", alignItems: "center" }}>
        <button className="btn btn-secondary" onClick={() => select(null)}>All folders</button>
        {current && <><span>/ {pathName(current)}</span>
          {current.parent_id && <button className="btn btn-secondary" onClick={() => select(current.parent_id)}>Up one folder</button>}</>}
      </div>
      <p className="file-info" style={{ marginTop: "10px" }}>
        {demo ? "Ready-made tests to run and inspect. Each test has its own result and evidence report."
          : "Group tests across applications. Running a folder includes its subfolders, one case at a time."}
      </p>
      {!demo && <div className="actions">
        <button className="btn btn-secondary" disabled={busy} onClick={() => { setName(""); setForm({}); }}>New folder</button>
        {current && <>
          <button className="btn btn-secondary" disabled={busy} onClick={() => { setName(current.name); setForm({ id: selected }); }}>Rename folder</button>
          <button className="btn btn-danger" disabled={busy} onClick={removeFolder}>Remove folder</button>
        </>}
      </div>}
      {form && !demo && <form onSubmit={saveFolder} style={{ marginTop: "12px", display: "flex", gap: "8px", flexWrap: "wrap" }}>
        <input className="step-edit" style={{ flex: "1 1 200px", minWidth: 0 }} aria-label="Folder name" maxLength={255} value={name} onChange={e => setName(e.target.value)} autoFocus />
        <button className="btn btn-primary" disabled={busy || !name.trim()}>{form.id ? "Save name" : "Create folder"}</button>
        <button type="button" className="btn btn-secondary" onClick={() => setForm(null)}>Cancel</button>
      </form>}
      {error && <p role="alert" style={{ color: "#b02a37", marginTop: "10px" }}>{error}</p>}
    </div>
    {folders.filter(f => f.parent_id === selected).sort((a,b) => a.name.localeCompare(b.name)).map(f =>
      <button key={f.id} className="app-card" style={{ width: "100%", textAlign: "left", border: "1px solid #d5d9dd", font: "inherit", color: "#333" }} onClick={() => select(f.id)}>
        <strong>{f.name}</strong><span style={{ float: "right" }}>Open →</span>
      </button>)}
    {loading && <div className="card">Loading folders and cases...</div>}
    {current && !loading && <div className="card">
      <h2>{current.name}</h2>
      {cases.length === 0 && <p className="file-info">No cases directly in this folder. A folder run also includes its subfolders.</p>}
      {cases.map(tc => <div key={tc.id} className="app-card" data-testid={"folder-case-" + tc.id}>
        <strong>{tc.title}</strong> <span className="file-info"> — {tc.application_name}</span>
        <details style={{ marginTop: "8px" }}><summary>Test steps</summary><ol>
          {(tc.steps || []).map((s,i) => <li key={i}>{s.description || s.user_text || s.intent || "No instruction recorded"}</li>)}
        </ol></details>
        <div className="actions">
          {tc.app_id && <button className="btn btn-secondary" onClick={() => onOpenApplication(tc.app_id)}>Open application</button>}
          {!demo && <label style={{ display: "flex", alignItems: "center", gap: "6px", maxWidth: "100%" }}>Move to <select style={{ padding: "5px", border: "1px solid #ccc", borderRadius: "4px", font: "inherit", maxWidth: "100%" }} aria-label={"Move " + tc.title + " to folder"} value={tc.folder_id}
            disabled={busy} onChange={e => moveCase(tc, e.target.value)}>
            {folders.map(f => <option key={f.id} value={f.id}>{pathName(f)}</option>)}
          </select></label>}
        </div>
      </div>)}
      {!demo && <label><input type="checkbox" checked={!headless} onChange={e => setHeadless(!e.target.checked)} /> Use my own browser (extension)</label>}
      {!headless && !demo && <select aria-label="Browser session" value={session} onChange={e => setSession(e.target.value)}>
        {!sessions.length && <option value="">Connect a browser first</option>}
        {sessions.map(s => <option key={s.session_id} value={s.session_id}>{s.session_id}</option>)}
      </select>}
      <div className="actions"><button className="btn btn-primary" disabled={busy || running || (!headless && !session)} onClick={startFolder}>Run folder</button></div>
    </div>}
    {run && <div className="card" aria-label="Folder run results">
      <h2>{run.status === "completed" ? "Folder run completed" : "Folder run in progress"}</h2>
      <p className="file-info">Selection fixed at start; each result belongs to its own case.</p>
      {running && <button className="btn btn-danger" disabled={busy || run.stop_requested}
        onClick={() => perform(async () => {
          await json("/folder-runs/" + run.id + "/stop", { method: "POST" });
          setRun(r => ({ ...r, stop_requested: true }));
        })}>{run.stop_requested ? "Stopping..." : "Stop folder run"}</button>}
      {run.cases.length === 0 && <p>No cases were selected; nothing was run.</p>}
      {run.cases.map((c,i) => <div key={c.id} className="app-card">
        <strong>{i + 1}. {c.title}</strong><span className="file-info"> — {c.application_name}, revision {c.version ?? "not recorded"}</span>
        <p style={{ marginTop: "6px", color: c.status === "passed" ? "#198754" : c.status === "failed" || c.status === "error" ? "#b02a37" : "#666" }}>{labels[c.status] || c.status}</p>
        {c.reason && <p className="file-info">{c.reason}</p>}
        {c.run_id && !["pending","running"].includes(c.status) &&
          <button className="btn btn-secondary" disabled={busy} onClick={() => download(c.run_id)}>Download case report</button>}
      </div>)}
    </div>}
  </div>;
}
if (typeof globalThis !== "undefined") globalThis.FolderPanel = FolderPanel;
