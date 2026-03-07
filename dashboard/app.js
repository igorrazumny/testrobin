const { useState, useCallback, useRef, useEffect } = React;

const API_BASE = "http://localhost:8100";

function App() {
  const [steps, setSteps] = useState(null);
  const [title, setTitle] = useState("");
  const [sourceFile, setSourceFile] = useState("");
  const [editingStep, setEditingStep] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [compiling, setCompiling] = useState(false);
  const [error, setError] = useState(null);
  const [dragOver, setDragOver] = useState(false);
  const [runId, setRunId] = useState(null);
  const [runStatus, setRunStatus] = useState(null);
  const fileRef = useRef(null);

  const handleUpload = useCallback(async (file) => {
    if (!file) return;
    setUploading(true);
    setError(null);
    try {
      const form = new FormData();
      form.append("file", file);
      const resp = await fetch(`${API_BASE}/test-cases/upload`, { method: "POST", body: form });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      setTitle(data.title || file.name);
      setSourceFile(data.source_file || file.name);
      setSteps(data.steps || []);
    } catch (e) {
      setError(`Upload failed: ${e.message}`);
    } finally {
      setUploading(false);
    }
  }, []);

  const handleCompile = useCallback(async () => {
    if (!fileRef.current?.files[0]) return;
    setCompiling(true);
    setError(null);
    try {
      const form = new FormData();
      form.append("file", fileRef.current.files[0]);
      const resp = await fetch(`${API_BASE}/test-cases/compile`, { method: "POST", body: form });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      setTitle(data.title);
      setSourceFile(data.source_file);
      setSteps(data.steps || []);
    } catch (e) {
      setError(`Compile failed: ${e.message}`);
    } finally {
      setCompiling(false);
    }
  }, []);

  const handleDrop = useCallback((e) => {
    e.preventDefault();
    setDragOver(false);
    const file = e.dataTransfer.files[0];
    if (file) handleUpload(file);
  }, [handleUpload]);

  const handleFileChange = useCallback((e) => {
    const file = e.target.files[0];
    if (file) handleUpload(file);
  }, [handleUpload]);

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
    setEditingStep(null);
    setRunId(null);
    setRunStatus(null);
    if (fileRef.current) fileRef.current.value = "";
  }, []);

  const handleExecute = useCallback(async (sessionId) => {
    if (!steps || !sessionId) return;
    setError(null);
    try {
      const resp = await fetch(`${API_BASE}/runs/start`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId, steps }),
      });
      const data = await resp.json();
      if (data.error) { setError(data.error); return; }
      setRunId(data.run_id);
    } catch (e) {
      setError(`Execute failed: ${e.message}`);
    }
  }, [steps]);

  // Poll run status
  useEffect(() => {
    if (!runId) return;
    const poll = setInterval(async () => {
      try {
        const resp = await fetch(`${API_BASE}/runs/${runId}`);
        const data = await resp.json();
        if (data.error) return;
        setRunStatus(data);
        if (data.status === "completed" || data.status === "aborted") {
          clearInterval(poll);
        }
      } catch (e) { /* ignore polling errors */ }
    }, 1000);
    return () => clearInterval(poll);
  }, [runId]);

  return (
    <div className="app">
      <h1>TestRobin</h1>

      {error && (
        <div className="card" style={{ borderLeft: "3px solid #dc3545" }}>
          <p style={{ color: "#ea868f" }}>{error}</p>
        </div>
      )}

      {!steps ? (
        <UploadCard
          fileRef={fileRef}
          uploading={uploading}
          dragOver={dragOver}
          onDrop={handleDrop}
          onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
          onDragLeave={() => setDragOver(false)}
          onFileChange={handleFileChange}
        />
      ) : (
        <>
          <StepReview
            title={title}
            sourceFile={sourceFile}
            steps={steps}
            editingStep={editingStep}
            compiling={compiling}
            onEdit={setEditingStep}
            onUpdate={updateStep}
            onCompile={handleCompile}
            onReset={handleReset}
            onExecute={handleExecute}
            hasCompiled={steps.length > 0 && !!steps[0].action_type}
          />
          {runStatus && <ExecutionPanel runStatus={runStatus} />}
        </>
      )}
    </div>
  );
}

function UploadCard({ fileRef, uploading, dragOver, onDrop, onDragOver, onDragLeave, onFileChange }) {
  return (
    <div className="card">
      <h2>Upload Test Case</h2>
      <div
        className={`upload-zone ${dragOver ? "dragover" : ""}`}
        onDrop={onDrop}
        onDragOver={onDragOver}
        onDragLeave={onDragLeave}
        onClick={() => fileRef.current?.click()}
      >
        <p>{uploading ? "Uploading..." : "Drop a CSV, JSON, TXT, PDF, or DOCX file here"}</p>
        <p className="file-info">or click to browse</p>
      </div>
      <input
        ref={fileRef}
        type="file"
        accept=".csv,.json,.txt,.pdf,.docx"
        onChange={onFileChange}
        style={{ display: "none" }}
      />
    </div>
  );
}

function StepReview({ title, sourceFile, steps, editingStep, compiling, onEdit, onUpdate, onCompile, onReset, onExecute, hasCompiled }) {
  const [sessionId, setSessionId] = useState("");

  return (
    <>
      <div className="card">
        <h2>{title}</h2>
        <p className="file-info">Source: {sourceFile} | {steps.length} steps</p>
      </div>

      <div className="card">
        <h2>Steps {hasCompiled ? "(Compiled)" : "(Parsed)"}</h2>
        <ul className="step-list">
          {steps.map((step, i) => (
            <li key={i} className="step-item">
              <div className="step-num">{step.step_number || i + 1}</div>
              <div className="step-desc">
                {editingStep === i ? (
                  <input
                    className="step-edit"
                    value={step.description || step.intent || ""}
                    onChange={(e) => onUpdate(i, step.description !== undefined ? "description" : "intent", e.target.value)}
                    onBlur={() => onEdit(null)}
                    onKeyDown={(e) => e.key === "Enter" && onEdit(null)}
                    autoFocus
                  />
                ) : (
                  <span onClick={() => onEdit(i)} style={{ cursor: "pointer" }}>
                    {step.description || step.intent || "(empty)"}
                  </span>
                )}
                {step.expected_result && (
                  <div className="file-info">Expected: {step.expected_result}</div>
                )}
              </div>
              {step.action_type && (
                <span className="step-action">{step.action_type}</span>
              )}
            </li>
          ))}
        </ul>
      </div>

      <div className="actions">
        {!hasCompiled && (
          <button className="btn btn-primary" onClick={onCompile} disabled={compiling}>
            {compiling ? "Compiling..." : "Compile Steps"}
          </button>
        )}
        {hasCompiled && (
          <>
            <input
              className="step-edit"
              placeholder="Session ID (from extension)"
              value={sessionId}
              onChange={(e) => setSessionId(e.target.value)}
              style={{ width: "220px" }}
            />
            <button className="btn btn-success" onClick={() => onExecute(sessionId)} disabled={!sessionId}>
              Execute
            </button>
          </>
        )}
        <button className="btn btn-secondary" onClick={onReset}>Upload New</button>
      </div>
    </>
  );
}

function ExecutionPanel({ runStatus }) {
  const { status, current_step, total_steps, results, summary, run_id } = runStatus;
  const pct = total_steps > 0 ? ((results?.length || 0) / total_steps) * 100 : 0;
  const isDone = status === "completed" || status === "aborted";
  const statusClass = isDone ? (summary?.failed > 0 ? "failed" : "passed") : "running";

  const handleDownload = async () => {
    try {
      const resp = await fetch(`${API_BASE}/reports/${run_id}`);
      if (!resp.ok) return;
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `testrobin_evidence_${run_id.slice(0, 8)}.docx`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) { /* ignore */ }
  };

  return (
    <div className="card">
      <h2>Execution</h2>
      <div className="status-bar">
        <span className={`status-badge ${statusClass}`}>{status}</span>
        {!isDone && <span>Step {current_step} of {total_steps}</span>}
        {isDone && summary && (
          <span>{summary.passed} passed, {summary.failed} failed, {summary.errors} errors</span>
        )}
      </div>
      <div style={{ height: "4px", background: "#333", borderRadius: "2px", marginBottom: "12px" }}>
        <div style={{ height: "100%", width: `${pct}%`, background: "#4cc9f0", transition: "width 0.3s" }} />
      </div>
      {results && results.map((r, i) => (
        <div key={i} className="step-item">
          <div className="step-num">{r.step_number}</div>
          <div className="step-desc">{r.status}</div>
          {r.error && <span style={{ color: "#ea868f", fontSize: "12px" }}>{r.error}</span>}
        </div>
      ))}
      {isDone && (
        <div className="actions" style={{ marginTop: "12px" }}>
          <button className="btn btn-primary" onClick={handleDownload}>Download Report</button>
        </div>
      )}
    </div>
  );
}

const root = ReactDOM.createRoot(document.getElementById("root"));
root.render(<App />);
