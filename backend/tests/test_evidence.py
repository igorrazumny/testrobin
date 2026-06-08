"""Tests for evidence recorder."""

import base64

from backend.evidence import EvidenceRecord, StepEvidence, _hash_data_url


def _make_step(num, action="click", target="button"):
    return {
        "step_number": num,
        "intent": f"Step {num}",
        "action_type": action,
        "target": target,
        "value": None,
        "expected_result": "Success",
    }


def _make_result(status="done", evidence=None):
    return {"status": status, "evidence": evidence or {}}


def _make_data_url(content=b"test-image"):
    b64 = base64.b64encode(content).decode()
    return f"data:image/png;base64,{b64}"


def test_evidence_record_creation():
    rec = EvidenceRecord("r1", "Login Test", "login.csv")
    assert rec.run_id == "r1"
    assert rec.title == "Login Test"
    assert rec.overall_status == "pending"
    assert len(rec.steps) == 0


def test_add_step_evidence():
    rec = EvidenceRecord("r1", "Test", "test.csv")
    step = _make_step(1)
    result = _make_result("done")
    ev = rec.add_step_evidence(step, result)
    assert ev.step_number == 1
    assert ev.action_type == "click"
    assert ev.actual_status == "done"
    assert len(rec.steps) == 1


def test_step_with_screenshots():
    rec = EvidenceRecord("r1", "Test", "test.csv")
    step = _make_step(1)
    before = _make_data_url(b"before-img")
    after = _make_data_url(b"after-img")
    result = _make_result("done", {
        "before_screenshot": before,
        "after_screenshot": after,
        "before_dom": {"url": "http://test.com", "elementCount": 10},
        "after_dom": {"url": "http://test.com", "elementCount": 12},
    })
    ev = rec.add_step_evidence(step, result)
    assert ev.before_screenshot == before
    assert ev.after_screenshot == after
    assert "before" in ev.screenshot_hashes
    assert "after" in ev.screenshot_hashes
    assert len(ev.screenshot_hashes["before"]) == 64  # SHA-256 hex


def test_finalize_all_passed():
    rec = EvidenceRecord("r1", "Test", "test.csv")
    rec.add_step_evidence(_make_step(1), _make_result("done"))
    rec.add_step_evidence(_make_step(2), _make_result("done"))
    rec.finalize()
    assert rec.overall_status == "passed"
    assert rec.finished_at is not None


def test_finalize_with_failure():
    rec = EvidenceRecord("r1", "Test", "test.csv")
    rec.add_step_evidence(_make_step(1), _make_result("done"))
    rec.add_step_evidence(_make_step(2), _make_result("failed"))
    rec.finalize()
    assert rec.overall_status == "failed"


def test_finalize_with_error():
    rec = EvidenceRecord("r1", "Test", "test.csv")
    rec.add_step_evidence(_make_step(1), _make_result("error"))
    rec.finalize()
    assert rec.overall_status == "error"


def test_finalize_no_steps():
    rec = EvidenceRecord("r1", "Test", "test.csv")
    rec.finalize()
    assert rec.overall_status == "no_steps"


def test_to_dict():
    rec = EvidenceRecord("r1", "Test", "test.csv")
    rec.add_step_evidence(_make_step(1), _make_result("done"))
    rec.finalize()
    d = rec.to_dict()
    assert d["run_id"] == "r1"
    assert d["overall_status"] == "passed"
    assert d["total_steps"] == 1
    assert d["steps"][0]["actual_status"] == "done"


def test_get_screenshots():
    rec = EvidenceRecord("r1", "Test", "test.csv")
    before = _make_data_url(b"img1")
    after = _make_data_url(b"img2")
    rec.add_step_evidence(_make_step(1), _make_result("done", {
        "before_screenshot": before,
        "after_screenshot": after,
    }))
    shots = rec.get_screenshots()
    assert len(shots) == 2
    assert shots[0]["phase"] == "before"
    assert shots[1]["phase"] == "after"
    assert shots[0]["step"] == 1


def test_hash_data_url():
    data_url = _make_data_url(b"hello")
    h = _hash_data_url(data_url)
    assert len(h) == 64
    assert h == _hash_data_url(data_url)  # deterministic


def test_hash_empty():
    assert _hash_data_url("") == ""
    assert _hash_data_url(None) == ""


def test_step_evidence_to_dict():
    ev = StepEvidence(3)
    ev.intent = "Click save"
    ev.actual_status = "done"
    d = ev.to_dict()
    assert d["step_number"] == 3
    assert d["intent"] == "Click save"
    assert d["has_before_screenshot"] is False


def test_req573_user_text_captured_for_report_label():
    """REQ-573: the step's user_text (original editor text) is captured into the evidence so
    the PDF report can label the step with the user's wording, not the compiled/tool intent."""
    rec = EvidenceRecord("r1", "Test", "test.csv")
    ev = rec.add_step_evidence(
        {"step_number": 1, "intent": 'navigate({"url": "https://long"})',
         "user_text": "Open the survey form", "action_type": "navigate"},
        {"status": "done", "evidence": {}})
    assert ev.user_text == "Open the survey form"
    assert ev.to_dict()["user_text"] == "Open the survey form"


def test_req573_user_text_falls_back_to_description_then_intent():
    """REQ-573: with no user_text, fall back to description, then the compiled intent."""
    rec = EvidenceRecord("r1", "Test", "test.csv")
    ev_desc = rec.add_step_evidence(
        {"step_number": 1, "intent": "click(x)", "description": "Click the box", "action_type": "click"},
        {"status": "done", "evidence": {}})
    assert ev_desc.user_text == "Click the box"
    ev_intent = rec.add_step_evidence(
        {"step_number": 2, "intent": "click(y)", "action_type": "click"},
        {"status": "done", "evidence": {}})
    assert ev_intent.user_text == "click(y)"
