"""REQ-573 (amended 2026-11-07): regression cases, each reproduced here first.

Typed text never reaches the report or the record; a failed capture after a later action leaves the
After missing, and the focus click counts and captures; the marker is drawn on the page its coordinates
belong to; a tall picture is fitted to one page with its caption, and the ledger carries one line; the
configuration id covers the engine's effective settings and the resolved models; unknown history reads
Not recorded and an older pair keeps both pictures; the recorded criterion is carried and marked inferred;
the empty record is an execution error with incomplete evidence.
"""
import base64
import io
import json

import pytest
from PIL import Image

pytest.importorskip("fpdf")
pdfplumber = pytest.importorskip("pdfplumber")

import backend.agent_orchestrator as ao
from backend import execution_config, report
from backend.evidence import EvidenceRecord
from backend.orchestrator import RunStatus, StepStatus
from backend.tests.test_req573_capture_semantics import EMPTY, PAGE, TYPED, _cap, _harness, _run, _tool

T0 = 1794087568.0


def _url(color, size=(640, 400)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _b64(color, size):
    return _url(color, size).split(",", 1)[1]


def _record(steps):
    rec = EvidenceRecord("2b9750f8-f806-4135-9bec-f7a2a5c3e153", "Approve the record", "script", initiated_by="qa@example.com",
                         mode="headless", config_id="c0ffee123456", testrobin_version="2026.11.08", script_text="Open https://x")
    rec.created_at = T0
    for step, data in steps:
        rec.add_step_evidence(step, data)
    rec.finalize()
    rec.finished_at = T0 + 20
    rec.execution_summary = "Summary."
    return rec


def _pages(rec):
    data = report.generate_report(rec)
    doc = pdfplumber.open(io.BytesIO(data))
    return [(p.extract_text() or "", p) for p in doc.pages]


def _text(rec):
    return "\n".join(t for t, _ in _pages(rec))


def test_typed_text_never_reaches_the_report_or_the_record():
    typed_value = "Tr0ub4dor&3-not-for-the-report"  # what the visitor typed; it must stay out of every readable output
    rec = _record([({"step_number": 1, "user_text": "Enter the password from the approved test account"},
                    {"status": "done", "started_at": T0, "finished_at": T0 + 2, "step_summary": "Entered the password.",
                     "verification_method": "agent_done_pass",
                     "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": _url("white"), "before_at": T0,
                                  "after_screenshot": _url("blue"), "after_at": T0 + 1,
                                  "actions_done": [{"tool": "type_text", "args": {"x": 5, "y": 7, "text": typed_value},
                                                    "result": "done", "at": T0 + 0.5}]}})])
    assert typed_value not in json.dumps(rec.to_dict()) and typed_value not in json.dumps(rec.steps[0].to_dict())
    assert rec.steps[0].actions_done[0]["args"] == {"x": 5, "y": 7, "text_chars": len(typed_value)}
    text = _text(rec)
    assert typed_value not in text and f"type_text ({len(typed_value)} characters typed) at (5, 7) -> done" in text


def test_a_failed_capture_after_a_later_action_leaves_the_after_missing(monkeypatch):
    _harness(monkeypatch, replies=[_tool("click", '{"x": 3, "y": 3}'), _tool("click", '{"x": 4, "y": 4}')],
             captures=[_cap(PAGE, 1.0), _cap(TYPED, 2.0), None])
    run = _run(["Click 'Next' twice"])
    rd = run.results[0].result_data
    ev = rd["evidence"]
    assert run.status == RunStatus.ABORTED and rd["verification_method"] == "screenshot_timeout"
    assert ev["actions"] == 2 and "after_screenshot" not in ev and "after_at" not in ev
    assert ev["missing"] == "the browser returned no screenshot after click"
    assert ev["before_screenshot"].endswith(PAGE)  # the first action's picture is not shown as this After
    rec = EvidenceRecord("r", "t", "s")
    rec.add_step_evidence(run.results[0].action_sent, {**rd, "started_at": 1.0, "finished_at": 3.0})
    assert report.evidence_state(rec) == "incomplete, review required"
    assert [c for c, shot, _ in report.pictures(rec.steps[0]) if shot is None] == ["After"]


def test_the_focus_click_counts_as_an_action_and_captures_its_after(monkeypatch):
    _harness(monkeypatch, replies=[_tool("click", '{"x": 3, "y": 3}')], captures=[_cap(PAGE, 1.0), _cap(TYPED, 1.5)])
    run = _run(["Click on the search box"])
    rd = run.results[0].result_data
    ev = rd["evidence"]
    assert run.results[0].status == StepStatus.PASSED and rd["verification_method"] == "optimistic_focus"
    assert ev["actions"] == 1 and ev["after_screenshot"].endswith(TYPED) and ev["after_at"] == 1.5
    assert [d["tool"] for d in ev["actions_done"]] == ["click"] and "missing" not in ev
    _harness(monkeypatch, replies=[_tool("click", '{"x": 3, "y": 3}')], captures=[_cap(PAGE, 1.0), None])
    run = _run(["Click on the search box"])
    ev = run.results[0].result_data["evidence"]
    assert ev["actions"] == 1 and "after_screenshot" not in ev
    assert ev["missing"] == "the browser returned no screenshot after the focus click"


def test_the_marker_is_drawn_on_the_page_its_coordinates_belong_to(monkeypatch):
    white, green = _b64("white", (40, 40)), _b64("green", (40, 40))
    _harness(monkeypatch, replies=[_tool("click", '{"x": 3, "y": 3}'), _tool("navigate", '{"url": "https://x"}'),
                                   _tool("done", '{"result": "fail", "summary": "wrong page"}')],
             captures=[_cap(white, 1.0), _cap(white, 2.0), _cap(green, 3.0)])
    run = _run(["Click 'Go'"])
    ev = run.results[0].result_data["evidence"]
    assert ev["after_screenshot"].endswith(green)
    marker = Image.open(io.BytesIO(base64.b64decode(ev["marker_screenshot"].split(",", 1)[1]))).convert("RGB")
    assert marker.getpixel((38, 38)) == (255, 255, 255)  # the white page the click aimed at, not the green page after it


def test_a_tall_picture_is_fitted_to_one_page_with_its_caption():
    tall = _url("white", (390, 844))
    rec = _record([({"step_number": 1, "user_text": "Open the mobile view"},
                    {"status": "done", "started_at": T0, "finished_at": T0 + 2, "step_summary": "Opened.",
                     "verification_method": "agent_done_pass",
                     "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": tall, "before_at": T0,
                                  "after_screenshot": tall, "after_at": T0 + 1}})])
    for text, page in _pages(rec):
        for caption in ("Before - captured", "After - captured"):
            if caption in text:
                assert len(page.images) >= 1, f"{caption} on page {page.page_number} without its picture"
    assert "Shown at a reduced width so that it fits one page" in _text(rec)
    w, h = report._fit(tall)
    assert h == report.MAX_PICTURE_H and w < report.PICTURE_W
    assert report._fit(_url("white", (640, 400))) == (report.PICTURE_W, 75.0)  # the default stays 120 mm


def test_the_ledger_carries_the_observation_in_one_line_and_the_step_the_full_text():
    long = "The record was closed although its review was pending. " + "Detail " * 250 + "END-OF-OBSERVATION"
    rec = _record([({"step_number": 1, "user_text": "Try to close the record"},
                    {"status": "failed", "started_at": T0, "finished_at": T0 + 2, "step_summary": long,
                     "verification_method": "agent_done_fail",
                     "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": _url("white"), "before_at": T0,
                                  "after_screenshot": _url("red"), "after_at": T0 + 1}})])
    line = report.observed_line(rec.steps[0])
    assert len(line) == 160 and line.endswith("...") and "END-OF-OBSERVATION" not in line
    pages = _pages(rec)
    summary_page = next(t for t, _ in pages if "Execution ledger" in t)  # exceptions and ledger: one line each
    assert "END-OF-OBSERVATION" not in summary_page and "shown in one line here" in summary_page
    assert summary_page.count("...") >= 2  # the exception entry and the ledger row both end the line honestly
    assert any("END-OF-OBSERVATION" in t and "Step 1:" in t for t, _ in pages)  # the full text in the step's section


def test_the_configuration_covers_the_engines_effective_settings_and_the_resolved_models(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "openai")
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.setenv("COMPILE_PROVIDER", "redpill")
    monkeypatch.delenv("COMPILE_MODEL", raising=False)
    d = execution_config.describe()
    assert d["agent_model"] == "gpt-5.4" and d["compile_model"].startswith("unresolved")  # never a literal "default"
    assert d["engine"]["capture_retries"] == ao.CAPTURE_RETRIES
    assert set(d["engine"]) >= {"ai_call_max_retries", "frame_diff_fraction_tol", "frame_diff_intensity",
                                "scroll_stable_max_frames", "pointer_dwell_s"}
    cid = execution_config.config_id()
    monkeypatch.setattr(ao, "CAPTURE_RETRIES", ao.CAPTURE_RETRIES + 6)
    cid2 = execution_config.config_id()
    monkeypatch.setattr(ao, "FRAME_DIFF_FRACTION_TOL", 0.9)
    cid3 = execution_config.config_id()
    assert len({cid, cid2, cid3}) == 3  # each effective setting changes the id


def test_unknown_history_reads_not_recorded_and_an_older_pair_keeps_both_pictures():
    rec = _record([({"step_number": 1, "user_text": "Open https://old.example", "expected_result": "The page opens"},
                    {"status": "done", "started_at": T0, "finished_at": T0 + 1,
                     "evidence": {"before_screenshot": _url("white"), "after_screenshot": _url("blue")}}),
                   ({"step_number": 2, "user_text": "Click 'Go'"},
                    {"status": "done", "started_at": T0 + 1, "finished_at": T0 + 2, "evidence": {"before_screenshot": _url("green")}})])
    assert rec.steps[0].actions_done is None and report.did(rec.steps[0]) == "Not recorded"
    captions = [c for c, shot, _ in report.pictures(rec.steps[0])]
    assert captions == [f"Before ({report.LEGACY_NOTE})",
                        f"After ({report.LEGACY_NOTE})"]
    assert [c for c, _, _ in report.pictures(rec.steps[1])] == [
        report.LEGACY_SINGLE]
    assert report.criterion(rec.steps[0]) == "The page opens (source not recorded)"
    text = _text(rec)
    assert "What TestRobin did Not recorded" in text and "no page action" not in text


def test_the_recorded_criterion_is_carried_through_the_run_and_marked_inferred(monkeypatch):
    _harness(monkeypatch, replies=[_tool("done", '{"result": "pass", "summary": "Approved is shown"}')], captures=[_cap(PAGE, 1.0)])
    from backend.orchestrator import ExecutionRun
    import asyncio
    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1, "description": "Check the state",
                                                           "user_text": "Check the state", "expected_result": "Record state is Approved"}])

    async def ws_send(_msg):
        return None
    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    sent = run.results[0].action_sent
    assert (sent["expected_result"], sent["criterion_source"]) == ("Record state is Approved", "inferred")
    rec = EvidenceRecord("r", "t", "s")
    ev = rec.add_step_evidence(sent, {**run.results[0].result_data, "started_at": 1.0, "finished_at": 2.0})
    assert report.criterion(ev) == "inferred by TestRobin, not an approved criterion: Record state is Approved"
    assert report.criterion(EvidenceRecord("r2", "t", "s").add_step_evidence(
        {"step_number": 1, "expected_result": "Approved", "criterion_source": "user"}, {"status": "done"})) == "Approved"


def test_the_empty_record_is_an_execution_error_with_incomplete_evidence():
    rec = _record([])
    assert report.outcome(rec) == "EXECUTION ERROR" and report.evidence_state(rec) == "incomplete, review required"
    text = _text(rec)
    assert "No step was executed: the run ended before its first step." in text and "EXECUTION ERROR" in text


def test_typed_text_never_leaves_the_engine_in_any_record(monkeypatch):
    """The engine's own result dict (the run's results, their stream, the traces, GET /runs/<id>) carried the
    raw action list; the redaction now happens where the action is recorded."""
    import asyncio
    import httpx
    from backend import main
    typed_value = "Tr0ub4dor&3-run-response"
    _harness(monkeypatch, replies=[_tool("type_text", json.dumps({"x": 5, "y": 5, "text": typed_value})),
                                   _tool("done", '{"result": "pass", "summary": "entered the value"}')],
             captures=[_cap(EMPTY, 1.0), _cap(TYPED, 2.0)])
    run = _run(["Enter the value from the approved account into the field"])
    assert typed_value not in json.dumps(run.to_dict())
    assert run.results[0].result_data["evidence"]["actions_done"][0]["args"] == {"x": 5, "y": 5, "text_chars": len(typed_value)}
    main.active_runs[run.run_id] = run
    try:
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
                return await c.get(f"/runs/{run.run_id}")
        r = asyncio.run(go())
    finally:
        main.active_runs.pop(run.run_id, None)
    assert r.status_code == 200 and typed_value not in r.text and "text_chars" in r.text
    # an older caller recording a type_text directly: neither the arguments nor the intent carry the text
    from backend.orchestrator import ExecutionRun
    direct = ExecutionRun(run_id="d", session_id="s", steps=[{"step_number": 1, "description": "type"}])
    ao._record_step(direct, 0, "type_text", {"x": 1, "y": 2, "text": typed_value}, StepStatus.PASSED, None, screenshot_b64=TYPED)
    assert typed_value not in json.dumps(direct.to_dict()) and direct.results[0].result_data["args"]["text_chars"] == len(typed_value)


def test_a_ledger_row_stays_whole_whatever_the_length_of_its_fields():
    crit = "CRITERION-FIRST " + "Required condition continues. " * 100 + " CRITERION-END"
    instr = "INSTRUCTION-FIRST " + "and then the next part of the instruction " * 60 + " INSTRUCTION-END"
    rec = _record([({"step_number": 1, "user_text": instr, "expected_result": crit, "criterion_source": "user"},
                    {"status": "done", "started_at": T0, "finished_at": T0 + 2, "step_summary": "ok", "verification_method": "agent_done_pass",
                     "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": _url("white"), "before_at": T0,
                                  "after_screenshot": _url("blue"), "after_at": T0 + 1}})])
    pages = _pages(rec)
    ledger = [t for t, _ in pages if "Execution ledger" in t]
    assert len(ledger) == 1, "the ledger and its row fit one page"
    assert "INSTRUCTION-FIRST" in ledger[0] and "CRITERION-FIRST" in ledger[0] and "Passed" in ledger[0]
    assert "CRITERION-END" not in ledger[0] and "INSTRUCTION-END" not in ledger[0]
    assert any("CRITERION-END" in t for t, _ in pages) and any("INSTRUCTION-END" in t for t, _ in pages)  # the full fields in the step's section
    assert report._one_line("a\nb", 10) == "a" and report._one_line("x" * 20, 10) == "xxxxxxx..."


def test_a_legacy_record_claims_no_capture_date():
    rec = _record([({"step_number": 1, "user_text": "Open"}, {"status": "done", "evidence": {"before_screenshot": _url("green")}})])
    captions = [c for c, _, _ in report.pictures(rec.steps[0])]
    assert captions == [report.LEGACY_SINGLE] and "2026" not in report.LEGACY_SINGLE and "legacy" in report.LEGACY_SINGLE


def test_the_report_waits_for_the_narrative_bounded_and_never_changes_once_served(monkeypatch):
    """Clause 6 as amended 2026-11-08: 202 while the narrative is pending within the
    wait; 200 and the same bytes once attached; after the wait the deterministic summary is served and a late
    narrative is discarded; an unfinished run and a run with the overview off."""
    import asyncio
    import time as _time
    import httpx
    from backend import main
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "true")
    rec = _record([({"step_number": 1, "user_text": "Open the page"},
                    {"status": "done", "started_at": T0, "finished_at": T0 + 1, "step_summary": "Opened.", "verification_method": "agent_done_pass",
                     "evidence": {"capture_semantics": 2, "actions": 0, "before_screenshot": _url("white"), "before_at": T0}})])
    rec.finalize(narrative_pending=True)
    assert rec.narrative_state == "pending" and not rec.report_ready()
    main.active_evidence[rec.run_id] = rec

    async def get():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
            return await c.get(f"/reports/{rec.run_id}")
    try:
        r = asyncio.run(get())
        assert r.status_code == 202 and r.headers.get("retry-after") == "3" and "being completed" in r.json()["message"]
        monkeypatch.setattr(rec, "generate_execution_summary_narrative", lambda: "The narrative.")
        asyncio.run(rec.attach_narrative_async())
        assert rec.report_ready() and rec.execution_summary == "The narrative."
        r1, r2 = asyncio.run(get()), asyncio.run(get())
        assert r1.status_code == 200 and r1.content[:5] == b"%PDF-" and r1.content == r2.content
        rec.finalize(narrative_pending=True)
        rec.narrative_deadline = _time.time() - 1  # the wait has passed without a narrative
        assert rec.report_ready() and rec.narrative_state == "settled"
        served = asyncio.run(get()).content
        monkeypatch.setattr(rec, "generate_execution_summary_narrative", lambda: "Too late.")
        asyncio.run(rec.attach_narrative_async())
        assert rec.execution_summary != "Too late." and asyncio.run(get()).content == served
    finally:
        main.active_evidence.pop(rec.run_id, None)
    unfinished = EvidenceRecord("r-unfinished", "t", "s")
    assert not unfinished.report_ready()
    monkeypatch.setenv("TESTROBIN_GENERATE_OVERVIEW", "false")
    off = EvidenceRecord("r-off", "t", "s")
    off.finalize(narrative_pending=True)
    assert off.narrative_state == "settled" and off.report_ready()  # nothing to wait for
    batch = EvidenceRecord("r-batch", "t", "s")
    batch.finalize()
    assert batch.report_ready()  # the batch path attaches no narrative


def test_every_action_is_listed_with_its_result_and_its_time():
    """Clause 3 as amended 2026-11-08: the step's section lists every page action with its result and time; a
    first attempt that failed stays next to the one that succeeded; an unknown time reads Not recorded."""
    t1, t2 = T0 + 3.0, T0 + 9.0
    rec = _record([({"step_number": 1, "user_text": "Click 'Submit'"},
                    {"status": "done", "started_at": T0, "finished_at": T0 + 12, "step_summary": "Submitted.", "verification_method": "agent_done_pass",
                     "evidence": {"capture_semantics": 2, "actions": 3, "before_screenshot": _url("white"), "before_at": T0,
                                  "after_screenshot": _url("blue"), "after_at": T0 + 11,
                                  "actions_done": [{"tool": "click", "args": {"x": 1, "y": 2}, "result": "failed", "at": t1},
                                                   {"tool": "click", "args": {"x": 1, "y": 2}, "result": "done", "at": t2},
                                                   {"tool": "wait", "args": {}, "result": "done"}]}})])
    line = report.did(rec.steps[0])
    assert line == (f"click at (1, 2) -> failed at {report._iso(t1)}; click at (1, 2) -> done at {report._iso(t2)}; "
                    f"wait -> done at Not recorded")
    text = _text(rec)
    assert report._iso(t1) in text and report._iso(t2) in text and "-> failed at" in text
