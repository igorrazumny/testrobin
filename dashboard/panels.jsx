// The dashboard's panels around a run: generating and analysing test cases, a system's runs, documents and saved
// test cases, the script editor, and the systems list with its forms. Moved out of app.jsx unchanged (2026-11-18)
// so that neither file is over the repository's 1500-line limit; nothing here behaves differently.
//
// A separate browser script, loaded before app.compiled.js (dashboard/index.html). It declares no top-level name
// but its components: hooks are called as React.useState and so on, because a second top-level `const { useState }`
// in the page's shared script scope would be a redeclaration and stop the page. What it uses of app.jsx (API_BASE,
// IN_IFRAME, REPORT_COMPLETING, _signingOut, authFetch, fetchReport, isDemo, randomPlaceholder) is read when a
// component runs, by which time app.compiled.js has loaded; app.jsx also puts them on globalThis for the tests,
// where each file is a module of its own.

function GeneratePanel({ onAccept }) {
  const [requirements, setRequirements] = React.useState("");
  const [generating, setGenerating] = React.useState(false);
  const [result, setResult] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [expanded, setExpanded] = React.useState(null);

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
  const [requirements, setRequirements] = React.useState("");
  const [testCaseText, setTestCaseText] = React.useState("");
  const [analyzing, setAnalyzing] = React.useState(false);
  const [result, setResult] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [expanded, setExpanded] = React.useState(null);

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
  const [runs, setRuns] = React.useState(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState(null);
  const [expanded, setExpanded] = React.useState(null);
  const [downloadingId, setDownloadingId] = React.useState(null);

  React.useEffect(() => {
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
  const [docs, setDocs] = React.useState([]);
  const [uploading, setUploading] = React.useState(false);
  const [expanded, setExpanded] = React.useState(true);
  const fileRef = React.useRef(null);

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

  React.useEffect(() => { loadDocs(); }, [appId]);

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
  const [title, setTitle] = React.useState(tc.title);
  const [stepsText, setStepsText] = React.useState(JSON.stringify(tc.steps || [], null, 2));
  const [recompile, setRecompile] = React.useState(false);
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState(null);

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
  const [cases, setCases] = React.useState([]);
  const [loading, setLoading] = React.useState(true);
  const [editingId, setEditingId] = React.useState(null);
  const [selected, setSelected] = React.useState(new Set());
  const [batchStatus, setBatchStatus] = React.useState(null);

  const loadCases = () => {
    setLoading(true);
    authFetch(`/applications/${appId}/test-cases`)
      .then((r) => r.json())
      .then((data) => { setCases(data.test_cases || []); setLoading(false); })
      .catch(() => setLoading(false));
  };

  React.useEffect(() => { loadCases(); setSelected(new Set()); }, [appId]);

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
  const [executing, setExecuting] = React.useState(false);
  // REQ-586: headless is the DEFAULT execution mode (server-side, no install,
  // no window to lose). The extension — the user's OWN browser, the only way to
  // reach targets behind their login/session or on their internal network — is
  // an explicit opt-in. `headless` defaults true; the toggle below opts INTO the
  // extension, so checked = use-my-own-browser = !headless.
  const [headless, setHeadless] = React.useState(true);
  const [uploading, setUploading] = React.useState(false);
  const [error, setError] = React.useState(null);
  const [fileHandle, setFileHandle] = React.useState(null); // File System Access API handle
  const [saveStatus, setSaveStatus] = React.useState(null); // "saved" briefly after successful save
  const saveTimerRef = React.useRef(null);
  const textareaRef = React.useRef(null);
  const lineNumRef = React.useRef(null);
  const fileRef = React.useRef(null);

  React.useEffect(() => () => { if (saveTimerRef.current) clearTimeout(saveTimerRef.current); }, []);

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
  const [apps, setApps] = React.useState(null);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState(null);
  const [showCreate, setShowCreate] = React.useState(false);
  const [editingApp, setEditingApp] = React.useState(null);

  const loadApps = () => {
    setLoading(true);
    authFetch("/applications")
      .then((r) => r.json())
      .then((data) => { setApps(data.applications || []); setLoading(false); })
      .catch((e) => { if (!_signingOut) setError(`Failed to load: ${e.message}`); setLoading(false); });
  };

  React.useEffect(() => { loadApps(); }, []);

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
  const [name, setName] = React.useState(app.name);
  const [url, setUrl] = React.useState(app.url || "");
  const [description, setDescription] = React.useState(app.description || "");
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState(null);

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
  const [name, setName] = React.useState("");
  const [url, setUrl] = React.useState("");
  const [description, setDescription] = React.useState("");
  const [saving, setSaving] = React.useState(false);
  const [error, setError] = React.useState(null);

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

// REQ-481 clause 7b: the state of an ended run's evidence, as the server reads it from what is stored
// (GET /evidence/{run}/state). Complete evidence, and a run whose evidence is not kept, show nothing. While it reads
// "being saved" it is asked again every 5 seconds, for at most ten minutes; every ask is marked as background, so
// showing a state never keeps TestRobin awake (REQ-594 clause 5). An answer that cannot be read is said so: never
// shown as complete, never as incomplete.
const EVIDENCE_QUIET = ["complete", "not_kept"], EVIDENCE_SHOWN = ["saving", "failed", "stopped", "not_saved", "unknown"];
const EVIDENCE_UNREAD = { state: "unknown", text: "This run's evidence state could not be read. Reload the page to try again." };
function EvidenceState({ runId, done }) {
  const [said, setSaid] = React.useState(null);
  React.useEffect(() => {
    setSaid(null);
    if (!runId || !done) return;
    let alive = true, timer = null, asks = 0;
    // Only an answer in the server's own form counts: a successful response, a state this page knows, and its
    // sentence where the state shows one. Anything else is unreadable, never silently nothing.
    const read = d => d && (EVIDENCE_QUIET.includes(d.state) || (EVIDENCE_SHOWN.includes(d.state) && typeof d.text === "string" && d.text)) ? d : EVIDENCE_UNREAD;
    const ask = () => authFetch(`${API_BASE}/evidence/${runId}/state`, { headers: { "X-TestRobin-Background": "1" } })
      .then(r => (r.ok ? r.json() : null)).then(d => {
        if (!alive) return;
        const got = read(d);
        setSaid(got);
        if (got.state === "saving" && ++asks < 120) timer = setTimeout(ask, 5000);
      }).catch(() => { if (alive && !_signingOut) setSaid(EVIDENCE_UNREAD); });
    ask();
    return () => { alive = false; clearTimeout(timer); };
  }, [runId, done]);
  if (!said || EVIDENCE_QUIET.includes(said.state)) return null;
  const quiet = said.state === "saving";
  return (
    <div className="card" data-testid="evidence-state" role={quiet ? "status" : "alert"}
         style={quiet ? { borderLeft: "4px solid #9aa5b1", background: "#f6f8fa" } : { borderLeft: "4px solid #c62828", background: "#fdecea" }}>
      <p style={{ margin: 0, fontSize: "13px", color: quiet ? "#3d4852" : "#7f1d1d" }}>{said.text}</p>
      {said.note && <p style={{ margin: "8px 0 0", fontSize: "13px", color: "#7f1d1d" }}>{said.note}</p>}
    </div>
  );
}

// For app.jsx and the tests (in the browser, top-level functions are already on window)
if (typeof globalThis !== "undefined") {
  Object.assign(globalThis, { EvidenceState, GeneratePanel, GapAnalysisPanel, RunHistoryPanel, AppDocuments, TestCaseEditor, TestCasePanel, ScriptEditorPanel, ApplicationList, EditApplicationForm, CreateApplicationForm });
}
