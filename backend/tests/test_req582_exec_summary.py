"""REQ-582: a verbal overview of the WHOLE test set in the PDF Execution Summary.

Covers: the report renders record.execution_summary above the counts; a deterministic fallback
when it's empty; no overflow; the narrative generator is best-effort (env-gated + model-failure
-> fallback) and uses the model text when available; the agent's done(summary) is plumbed into
StepEvidence. The narrative tests stub the provider (no real model call).
"""

import io

import pytest

pytest.importorskip("fpdf")
pdfplumber = pytest.importorskip("pdfplumber")

from backend.evidence import EvidenceRecord, StepEvidence  # noqa: E402
from backend.report import generate_report  # noqa: E402
from backend import inference_provider  # noqa: E402


def _rec(steps, overall="passed", exec_summary=None):
    rec = EvidenceRecord("r", "Demo survey", "script.txt")
    for st in steps:
        s = StepEvidence(st["n"])
        s.user_text = st.get("text", "")
        s.actual_status = st["status"]
        s.step_summary = st.get("summary", "")
        s.started_at, s.finished_at = 1.0, 2.0
        rec.steps.append(s)
    rec.finished_at = 2.0
    rec.overall_status = overall
    if exec_summary is not None:
        rec.execution_summary = exec_summary
    return rec


def _pdf_text(rec):
    with pdfplumber.open(io.BytesIO(generate_report(rec))) as p:
        return "\n".join((pg.extract_text() or "") for pg in p.pages)


def test_overview_rendered_in_execution_summary():
    rec = _rec([{"n": 1, "text": "Navigate", "status": "done"}],
               exec_summary="The agent completed the demo survey end to end; the single step passed.")
    txt = _pdf_text(rec)
    assert "The agent completed the demo survey end to end" in txt
    # it sits in the Execution Summary section, before the per-step Appendix
    assert txt.find("The agent completed the demo survey") < txt.find("Appendix")


def test_fallback_when_execution_summary_empty():
    rec = _rec([{"n": 1, "status": "done"}, {"n": 2, "status": "failed"}], overall="failed", exec_summary="")
    txt = _pdf_text(rec)
    assert "Executed 2 steps" in txt and "1 passed" in txt and "1 failed" in txt


def test_no_overflow_with_long_overview():
    long_overview = "The test set executed a comprehensive demo AI-readiness survey. " * 10
    rec = _rec([{"n": i, "status": "done"} for i in range(1, 6)], exec_summary=long_overview)
    with pdfplumber.open(io.BytesIO(generate_report(rec))) as p:
        for pg in p.pages:
            over = [c for c in pg.chars if c["x1"] > pg.width - 28]
            assert not over, f"{len(over)} char(s) past the margin on a page"


def test_finalize_sets_fallback_reflecting_failure():
    rec = _rec([{"n": 1, "status": "done"}, {"n": 2, "status": "failed"}], overall="passed")
    rec.finalize()  # recomputes overall_status AND sets execution_summary = fallback
    assert rec.overall_status == "failed"
    assert "failed" in rec.execution_summary.lower()
    assert "Overall status: failed" in rec.execution_summary


def test_narrative_disabled_by_env_returns_fallback(monkeypatch):
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "false")
    rec = _rec([{"n": 1, "status": "done"}])
    assert rec.generate_execution_summary_narrative() == rec._fallback_summary()


def test_narrative_falls_back_on_model_error(monkeypatch):
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "true")

    def _boom(*a, **k):
        raise RuntimeError("provider down")

    monkeypatch.setattr(inference_provider, "call_chat", _boom)
    rec = _rec([{"n": 1, "text": "Navigate", "status": "done"}])
    assert rec.generate_execution_summary_narrative() == rec._fallback_summary()


def test_narrative_uses_model_text_when_available(monkeypatch):
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "true")

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "  The survey was completed successfully.  "}}]}

    monkeypatch.setattr(inference_provider, "call_chat", lambda *a, **k: _Resp())
    rec = _rec([{"n": 1, "status": "done"}])
    assert rec.generate_execution_summary_narrative() == "The survey was completed successfully."


def test_step_summary_plumbed_into_evidence():
    rec = EvidenceRecord("r", "T", "f")
    rec.add_step_evidence(
        {"step_number": 1, "user_text": "Navigate", "action_type": "navigate"},
        {"status": "done", "step_summary": "Navigated to the form and verified it loaded", "evidence": {}})
    assert rec.steps[0].step_summary == "Navigated to the form and verified it loaded"
