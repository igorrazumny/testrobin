"""REQ-573 (amended 2026-11-07), clause 4: the engine records a step's Before (the page before its
first action) and After (the page the result was assessed on), each with its capture time and the
step's action count; a checking step has one picture; a missing picture is stated with its reason;
a step that was not run carries none. backend/agent_orchestrator.py and backend/evidence.py; the
model, the browser and the clock are stand-ins.
"""
import asyncio
import base64
import io
from unittest.mock import MagicMock

from PIL import Image

import backend.agent_orchestrator as ao
from backend.evidence import EvidenceRecord
from backend.orchestrator import ExecutionRun, RunStatus, StepStatus


def _png(color):
    buf = io.BytesIO()
    Image.new("RGB", (12, 12), color).save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


EMPTY, TYPED, PAGE = _png("white"), _png("blue"), _png("green")


def _cap(b64, at):
    return {"b64": b64, "image_width": 12, "image_height": 12, "viewport_width": 12,
            "viewport_height": 12, "viewport_dpr": 1, "scroll_x": 0, "scroll_y": 0, "at": at}


def _tool(name, args):
    return {"choices": [{"message": {"content": "", "tool_calls": [
        {"id": "c", "function": {"name": name, "arguments": args}}]}}]}


def _harness(monkeypatch, replies, captures):
    """The loop with stand-ins: the model answers `replies` in order; each capture is the next of `captures`."""
    ri, ci = iter(replies), iter(captures)

    def fake_call(role, messages, **k):
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = next(ri)
        return r

    async def fake_cap(*a, **k):
        return next(ci)

    async def fake_exec(name, *a, **k):
        return "done"

    async def fake_wait(*a, **k):
        return {"status": "done"}

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(ao.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(ao, "_capture_screenshot", fake_cap)
    monkeypatch.setattr(ao, "_capture_stable_screenshot", fake_cap)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)
    monkeypatch.setattr(ao, "POINTER_DWELL_S", 0, raising=False)


def _run(steps):
    run = ExecutionRun(run_id="t", session_id="s",
                       steps=[{"step_number": i + 1, "description": d, "user_text": d} for i, d in enumerate(steps)])

    async def ws_send(_msg):
        return None
    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    return run


def test_an_acting_step_records_before_and_after_with_their_times(monkeypatch):
    _harness(monkeypatch,
             replies=[_tool("type_text", '{"x": 5, "y": 5, "text": "hello"}'),
                      _tool("done", '{"result": "pass", "summary": "typed hello"}')],
             captures=[_cap(EMPTY, 100.0), _cap(TYPED, 103.5)])
    run = _run(["Type 'hello' into the field"])
    rd = run.results[0].result_data
    ev = rd["evidence"]
    assert ev["before_screenshot"] == f"data:image/png;base64,{EMPTY}" and ev["before_at"] == 100.0
    assert ev["after_screenshot"] == f"data:image/png;base64,{TYPED}" and ev["after_at"] == 103.5
    assert (ev["actions"], ev["capture_semantics"]) == (1, 2) and "missing" not in ev and "not_run" not in ev
    assert rd["verification_method"] == "agent_done_pass"
    assert [(d["tool"], d["args"]["text_chars"], d["result"]) for d in ev["actions_done"]] == [("type_text", 5, "done")]  # never the text
    assert ev["actions_done"][0]["at"] >= 0
    assert ev["marker_screenshot"].startswith("data:image/png;base64,")  # drawn on the page the AI aimed on
    assert run.status == RunStatus.COMPLETED


def test_a_checking_step_has_one_picture_and_no_action(monkeypatch):
    _harness(monkeypatch, replies=[_tool("done", '{"result": "pass", "summary": "it says Form submitted"}')],
             captures=[_cap(PAGE, 7.0)])
    run = _run(["Check that the page says 'Form submitted'"])
    ev = run.results[0].result_data["evidence"]
    assert ev["before_screenshot"].endswith(PAGE) and ev["before_at"] == 7.0
    assert "after_screenshot" not in ev and (ev["actions"], ev["capture_semantics"]) == (0, 2)


def test_a_missing_picture_is_stated_with_its_reason(monkeypatch):
    _harness(monkeypatch, replies=[], captures=[None])
    run = _run(["Open https://example.com"])
    ev = run.results[0].result_data["evidence"]
    assert run.results[0].status == StepStatus.FAILED and run.status == RunStatus.ABORTED
    assert ev == {"capture_semantics": 2, "actions": 0,
                  "missing": "the browser returned no screenshot at the start of the step"}

    _harness(monkeypatch, replies=[_tool("click", '{"x": 3, "y": 3}')], captures=[_cap(PAGE, 1.0), None])
    run = _run(["Click 'Go'"])
    ev = run.results[0].result_data["evidence"]
    assert ev["before_screenshot"].endswith(PAGE) and "after_screenshot" not in ev
    assert ev["actions"] == 1 and ev["missing"] == "the browser returned no screenshot after click"


def test_a_step_that_was_not_run_carries_no_picture(monkeypatch):
    _harness(monkeypatch, replies=[_tool("done", '{"result": "fail", "summary": "no such button"}')],
             captures=[_cap(PAGE, 1.0)])
    run = _run(["Click 'Pay'", "Check that the page says 'Paid'"])
    first, padded = run.results
    assert first.status == StepStatus.FAILED and first.result_data["evidence"]["before_screenshot"].endswith(PAGE)
    assert padded.status == StepStatus.SKIPPED
    assert padded.result_data["evidence"] == {"capture_semantics": 2, "actions": 0, "not_run": True}
    assert padded.result_data["verification_method"] == "padded_skipped"


def test_an_older_caller_with_one_picture_records_it_as_the_after_state():
    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1, "description": "x"}])
    ao._record_step(run, 0, "click", {"x": 1, "y": 1}, StepStatus.PASSED, None, PAGE)
    ev = run.results[0].result_data["evidence"]
    assert ev["after_screenshot"].endswith(PAGE) and ev["after_at"] and "before_screenshot" not in ev
    assert (ev["actions"], ev["capture_semantics"]) == (1, 2)


def test_the_evidence_record_keeps_the_pictures_meaning_the_method_and_the_arguments():
    rec = EvidenceRecord("r", "Form", "script")
    ev = rec.add_step_evidence(
        {"step_number": 4, "user_text": "Type 'hello' into the 'Textarea' field", "action_type": "type_text"},
        {"status": "done", "started_at": 100.0, "finished_at": 103.9, "step_summary": "Entered hello.",
         "verification_method": "agent_done_pass", "args": {"result": "pass", "summary": "Entered hello."},
         "evidence": {"capture_semantics": 2, "actions": 1,
                      "actions_done": [{"tool": "type_text", "args": {"x": 5, "y": 5, "text": "hello"}, "result": "done", "at": 103.0}],
                      "before_screenshot": f"data:image/png;base64,{EMPTY}", "before_at": 100.0,
                      "after_screenshot": f"data:image/png;base64,{TYPED}", "after_at": 103.5}})
    d = ev.to_dict()
    assert (d["before_at"], d["after_at"], d["actions"], d["capture_semantics"]) == (100.0, 103.5, 1, 2)
    assert d["verification_method"] == "agent_done_pass" and d["tool_args"]["result"] == "pass"
    assert d["actions_done"][0]["args"] == {"x": 5, "y": 5, "text_chars": 5}  # the typed text itself never enters the record
    assert d["actions_done"][0]["at"] == 103.0 and "hello" not in str(d["actions_done"])
    assert d["missing"] is None and d["not_run"] is False
    assert set(d["screenshot_hashes"]) == {"before", "after"} and d["screenshot_hashes"]["before"] != d["screenshot_hashes"]["after"]
    missing = rec.add_step_evidence({"step_number": 5, "user_text": "Click 'Go'"},
                                    {"status": "failed", "evidence": {"capture_semantics": 2, "actions": 1,
                                                                      "missing": "the browser returned no screenshot after click"}})
    assert missing.missing.endswith("after click") and missing.before_screenshot is None
    old = rec.add_step_evidence({"step_number": 6, "user_text": "old"},
                                {"status": "done", "evidence": {"before_screenshot": f"data:image/png;base64,{PAGE}"}})
    assert old.capture_semantics is None and old.actions is None  # an older record: one picture, the after-state
    padded = rec.add_step_evidence({"step_number": 7, "user_text": "later"},
                                   {"status": "skipped", "evidence": {"capture_semantics": 2, "actions": 0, "not_run": True}})
    assert padded.not_run is True and padded.before_screenshot is None
