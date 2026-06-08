"""REQ-573: PDF report content tweaks — Execution Summary on page 2 (before the per-step
Appendix), and each step labeled with the user's ORIGINAL editor text (not the compiled
intent). Skipped where fpdf/pdfplumber aren't installed (local dev); runs in the deploy
image / CI where they are."""

import io

import pytest

pytest.importorskip("fpdf")          # report generation needs fpdf
pdfplumber = pytest.importorskip("pdfplumber")  # text extraction for the assertions

from backend.evidence import EvidenceRecord
from backend.report import generate_report


def _pdf_text():
    rec = EvidenceRecord("r", "Survey run", "f.csv")
    rec.add_step_evidence(
        {"step_number": 1, "intent": 'navigate({"url": "https://docs.google.com/forms/LONG"})',
         "user_text": "Open the survey form", "action_type": "navigate",
         "target": "https://docs.google.com/forms/LONG", "expected_result": "form loads"},
        {"status": "done", "evidence": {}})
    rec.finalize()
    pdf = generate_report(rec)
    with pdfplumber.open(io.BytesIO(pdf)) as p:
        return "\n".join((page.extract_text() or "") for page in p.pages)


def test_req573_summary_before_appendix():
    """The Execution Summary appears BEFORE the per-step Appendix (was at the end)."""
    txt = _pdf_text()
    s, a = txt.find("Execution Summary"), txt.find("Appendix")
    assert s != -1, "report must contain the Execution Summary"
    assert a != -1, "report must contain the Appendix"
    assert s < a, "Execution Summary must come before the per-step Appendix"


def test_req573_step_labeled_with_user_text():
    """The step heading uses the user's original text, not the compiled intent/tool-call."""
    txt = _pdf_text()
    assert "Open the survey form" in txt
