"""Tests for DOCX evidence report generator."""

import base64
import io
import time

from docx import Document

from backend.evidence import EvidenceRecord
from backend.report import generate_report, _fmt_ts as _format_ts, _fmt_dur as _format_duration


def _make_data_url(content=b"fake-png-data"):
    b64 = base64.b64encode(content).decode()
    return f"data:image/png;base64,{b64}"


def _make_record_with_steps():
    rec = EvidenceRecord("run-123", "Login Test", "login.csv")
    rec.add_step_evidence(
        {"step_number": 1, "intent": "Click Login", "action_type": "click",
         "target": "Login button", "value": None, "expected_result": "Page loads"},
        {"status": "done", "started_at": time.time(), "finished_at": time.time() + 0.5,
         "evidence": {}},
    )
    rec.add_step_evidence(
        {"step_number": 2, "intent": "Enter username", "action_type": "type",
         "target": "username field", "value": "admin", "expected_result": "Field filled"},
        {"status": "done", "started_at": time.time(), "finished_at": time.time() + 0.3,
         "evidence": {"before_screenshot": _make_data_url(), "after_screenshot": _make_data_url()}},
    )
    rec.finalize()
    return rec


def test_generate_report_returns_bytes():
    rec = _make_record_with_steps()
    result = generate_report(rec)
    assert isinstance(result, bytes)
    assert len(result) > 0


def test_generated_docx_is_valid():
    rec = _make_record_with_steps()
    docx_bytes = generate_report(rec)
    doc = Document(io.BytesIO(docx_bytes))
    # Should have content (paragraphs)
    assert len(doc.paragraphs) > 0


def test_report_contains_title():
    rec = _make_record_with_steps()
    docx_bytes = generate_report(rec)
    doc = Document(io.BytesIO(docx_bytes))
    text = "\n".join(p.text for p in doc.paragraphs)
    assert "Test Execution Evidence Report" in text


def test_report_contains_step_info():
    rec = _make_record_with_steps()
    docx_bytes = generate_report(rec)
    doc = Document(io.BytesIO(docx_bytes))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Click Login" in all_text
    assert "Enter username" in all_text


def test_report_contains_summary():
    rec = _make_record_with_steps()
    docx_bytes = generate_report(rec)
    doc = Document(io.BytesIO(docx_bytes))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "Execution Summary" in all_text


def test_report_contains_alcoa():
    rec = _make_record_with_steps()
    docx_bytes = generate_report(rec)
    doc = Document(io.BytesIO(docx_bytes))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    assert "ALCOA+" in all_text


def test_report_empty_record():
    rec = EvidenceRecord("empty", "Empty Test", "empty.csv")
    rec.finalize()
    docx_bytes = generate_report(rec)
    assert isinstance(docx_bytes, bytes)
    assert len(docx_bytes) > 0


def test_format_ts():
    ts = 1709856000.0  # 2024-03-08 00:00:00 UTC
    result = _format_ts(ts)
    assert "2024" in result
    assert "UTC" in result
    assert _format_ts(None) == "N/A"


def test_format_duration():
    assert "ms" in _format_duration(1000.0, 1000.5)
    assert "s" in _format_duration(1000.0, 1002.5)
    assert _format_duration(None, None) == "N/A"


def test_report_endpoint_not_found():
    from fastapi.testclient import TestClient
    from backend.main import app
    client = TestClient(app)
    r = client.get("/reports/nonexistent")
    assert r.status_code == 200
    assert "error" in r.json()
