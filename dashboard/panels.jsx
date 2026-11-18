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

// For app.jsx and the tests (in the browser, top-level functions are already on window)
if (typeof globalThis !== "undefined") {
  Object.assign(globalThis, { GeneratePanel, GapAnalysisPanel, RunHistoryPanel, AppDocuments, TestCaseEditor, TestCasePanel });
}
