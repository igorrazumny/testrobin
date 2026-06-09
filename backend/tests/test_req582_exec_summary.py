"""REQ-582: a verbal overview of the WHOLE test set in the PDF Execution Summary.

Covers: the report renders record.execution_summary above the counts; a deterministic fallback
when it's empty; no overflow; the narrative generator is best-effort (env-gated + model-failure
-> fallback) and uses the model text when available; the agent's done(summary) is plumbed into
StepEvidence. The narrative tests stub the provider (no real model call).
"""

import io
import logging
import re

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


def test_report_inline_fallback_matches_record_fallback_summary():
    """REQ-582: when execution_summary is empty, the report must render EXACTLY the same
    deterministic text as EvidenceRecord._fallback_summary() — so report.py's inline counts and
    the record's counts can never silently drift apart."""
    rec = _rec([{"n": 1, "status": "done"}, {"n": 2, "status": "failed"},
                {"n": 3, "status": "error"}, {"n": 4, "status": "skipped"}],
               overall="error", exec_summary="")
    # normalize wrapping whitespace introduced by multi_cell
    rendered = re.sub(r"\s+", " ", _pdf_text(rec))
    expected = re.sub(r"\s+", " ", rec._fallback_summary())
    assert expected in rendered, f"expected {expected!r} within {rendered!r}"


def test_finalize_logs_on_zero_step_record(caplog):
    """REQ-582: finalize() must log for ALL paths, including a 0-step run (the logger.info
    was previously inside the else branch and skipped empty runs)."""
    rec = _rec([])
    with caplog.at_level(logging.INFO, logger="testrobin"):
        rec.finalize()
    assert any("finalized" in r.message or "finalized" in r.getMessage() for r in caplog.records), \
        f"no finalize log emitted; saw {[r.getMessage() for r in caplog.records]}"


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


def test_narrative_prompt_conveys_failure_and_passes_kwargs(monkeypatch):
    """REQ-582: the provider is called with the bounded kwargs, and a FAILED run's prompt
    states the failure (so the model can't be steered to claim success)."""
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "true")
    captured = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    def _capture(role, messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return _Resp()

    monkeypatch.setattr(inference_provider, "call_chat", _capture)
    rec = _rec([{"n": 1, "text": "Navigate", "status": "done"},
                {"n": 2, "text": "Click submit", "status": "failed", "summary": "button not found"}],
               overall="failed")
    rec.generate_execution_summary_narrative()
    # provider contract: bounded output + timeout
    assert captured["kwargs"].get("max_completion_tokens") == 200
    assert "timeout" in captured["kwargs"]
    # the prompt for a FAILED run conveys the failure
    user = captured["messages"][-1]["content"]
    assert "failed" in user.lower()
    assert "Overall result: failed" in user


def test_sse_push_precedes_narrative_generation_in_run_finally():
    """REQ-582 (criterion 5): the run's terminal SSE push MUST fire before the ~2-15s narrative
    model call, or the live dashboard's 'running' spinner stalls for the model latency. The
    _run_and_trace finally is a nested closure (not cleanly unit-invokable in isolation), so this
    locks the ordering at the source level — a future swap breaks CI deterministically."""
    import pathlib
    src = pathlib.Path(__file__).resolve().parents[1] / "main.py"
    text = src.read_text()
    # scope to the _run_and_trace finally region so unrelated push_run_event calls don't confuse it
    start = text.index("async def _run_and_trace")
    # scope exactly to the function body (up to where the task is scheduled) so the window can't
    # truncate the finally as it grows.
    end = text.index("create_task(_run_and_trace())", start)
    region = text[start:end]
    i_push = region.index("push_run_event(run_id)")
    i_save = region.index("save_trace(run.to_dict())")
    i_db = region.index("if _db_run_id:")
    i_narr = region.index("attach_narrative_async")
    assert i_push < i_narr, "push_run_event(run_id) must precede attach_narrative_async in _run_and_trace"
    # All durable completion state (trace + DB status) must be persisted BEFORE the
    # up-to-30s narrative window, so a crash/refresh during narrative generation can't lose the
    # trace or leave a stale "running" status.
    assert i_save < i_narr, "save_trace(run.to_dict()) must precede attach_narrative_async (durability)"
    assert i_db < i_narr, "DB status update must precede attach_narrative_async (no stale 'running' during narrative)"


def test_attach_narrative_async_never_raises_on_gen_error():
    """REQ-582: attach_narrative_async must NOT propagate a provider error — the run finalize
    relies on it returning so it can persist the trace. Tested directly on the record (backend.main
    isn't importable in the minimal env; this guard is now a record method so it IS testable)."""
    import asyncio as _aio
    rec = _rec([{"n": 1, "status": "done"}])
    rec.finalize()  # sets the deterministic fallback
    fallback = rec.execution_summary

    def _boom():
        raise RuntimeError("provider exploded")

    rec.generate_execution_summary_narrative = _boom
    _aio.run(rec.attach_narrative_async(timeout=5))  # must NOT raise
    assert rec.execution_summary == fallback  # kept the fallback, never crashed finalize


def test_attach_narrative_async_timeout_keeps_fallback():
    """REQ-582: a hung provider must not block the run — wait_for fires and the fallback is
    kept (the late thread result is discarded), so the caller proceeds to save_trace."""
    import asyncio as _aio
    import time as _time
    rec = _rec([{"n": 1, "status": "done"}])
    rec.finalize()
    fallback = rec.execution_summary
    rec.generate_execution_summary_narrative = lambda: (_time.sleep(0.3) or "late narrative")
    _aio.run(rec.attach_narrative_async(timeout=0.05))  # wait_for fires before the thread returns
    assert rec.execution_summary == fallback  # the timed-out narrative did NOT overwrite it


def test_narrative_prompt_caps_pathological_step_text(monkeypatch):
    """REQ-582: a huge multi-paragraph step_summary/user_text must be capped in the PROMPT so it
    can't blow the model context window (silent degradation to fallback). The cap is prompt-only —
    StepEvidence keeps the full text."""
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "true")
    captured = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(inference_provider, "call_chat",
                        lambda role, messages, **k: (captured.update(messages=messages) or _Resp()))
    huge = "x" * 5000
    rec = _rec([{"n": 1, "text": huge, "status": "failed", "summary": huge}])
    rec.generate_execution_summary_narrative()
    user = captured["messages"][-1]["content"]
    # the 5000-char fields are truncated in the prompt (200 for text, 300 for the note) + ellipsis
    assert "…" in user
    assert user.count("x") <= 200 + 300 + 5  # capped, nowhere near 2*5000
    # but the stored evidence keeps the FULL text
    assert len(rec.steps[0].step_summary) == 5000


def test_narrative_rejects_refusal_and_short_replies(monkeypatch):
    """REQ-582: a refusal ('I'm sorry, I cannot…') or a too-short reply must NOT land in the
    audit report — the deterministic fallback is kept instead. A normal narrative is still used."""
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "true")

    def _make(content):
        class _R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": content}}]}
        return _R()

    rec = _rec([{"n": 1, "status": "done"}])
    for junk in ("I'm sorry, I cannot help with that request.", "As an AI, I can't.", "ok", ""):
        monkeypatch.setattr(inference_provider, "call_chat",
                            lambda role, messages, _c=junk, **k: _make(_c))
        assert rec.generate_execution_summary_narrative() == rec._fallback_summary(), \
            f"junk reply {junk!r} should have fallen back"
    # a normal narrative passes the gate and is used verbatim — INCLUDING a legitimate failure
    # narrative that says "could not"/"cannot" (must NOT trip the refusal gate)
    for good in (
        "The agent completed the demo survey end to end; the single step passed cleanly.",
        "The run could not locate the submit button, so step 5 failed; the test cannot be "
        "considered passed and the overall result is a failure.",
    ):
        monkeypatch.setattr(inference_provider, "call_chat", lambda role, messages, _g=good, **k: _make(_g))
        assert rec.generate_execution_summary_narrative() == good, f"legit narrative wrongly rejected: {good!r}"


def test_step_summary_plumbed_into_evidence():
    rec = EvidenceRecord("r", "T", "f")
    rec.add_step_evidence(
        {"step_number": 1, "user_text": "Navigate", "action_type": "navigate"},
        {"status": "done", "step_summary": "Navigated to the form and verified it loaded", "evidence": {}})
    assert rec.steps[0].step_summary == "Navigated to the form and verified it loaded"
