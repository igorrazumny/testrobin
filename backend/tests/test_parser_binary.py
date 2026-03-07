"""Tests for PDF and DOCX test case parsing (TR-406)."""

import io
import json

import pdfplumber
from docx import Document as DocxDocument
from fpdf import FPDF

from backend.parser import parse_test_case_bytes


def _make_pdf_text(lines: list[str]) -> bytes:
    """Create a minimal PDF with text lines."""
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    for line in lines:
        pdf.cell(0, 10, line, new_x="LMARGIN", new_y="NEXT")
    return pdf.output()


def _make_docx_paragraphs(lines: list[str]) -> bytes:
    """Create a DOCX with paragraph lines."""
    doc = DocxDocument()
    for line in lines:
        doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_docx_table(headers: list[str], rows: list[list[str]]) -> bytes:
    """Create a DOCX with a table."""
    doc = DocxDocument()
    table = doc.add_table(rows=1 + len(rows), cols=len(headers))
    for i, h in enumerate(headers):
        table.rows[0].cells[i].text = h
    for r_idx, row in enumerate(rows):
        for c_idx, val in enumerate(row):
            table.rows[r_idx + 1].cells[c_idx].text = val
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# --- PDF tests ---

def test_parse_pdf_numbered_steps():
    raw = _make_pdf_text([
        "1. Navigate to recipe page",
        "2. Click Create New",
        "3. Enter recipe name",
    ])
    result = parse_test_case_bytes(raw, "test.pdf")
    assert len(result["steps"]) == 3
    assert result["steps"][0]["step_number"] == 1
    assert "Navigate" in result["steps"][0]["description"]


def test_parse_pdf_step_prefix():
    raw = _make_pdf_text([
        "Step 1: Open browser",
        "Step 2: Login to PKM",
    ])
    result = parse_test_case_bytes(raw, "test.pdf")
    assert len(result["steps"]) == 2
    assert result["steps"][1]["description"] == "Login to PKM"


def test_parse_pdf_empty():
    # Minimal blank PDF
    pdf = FPDF()
    pdf.add_page()
    raw = pdf.output()
    result = parse_test_case_bytes(raw, "empty.pdf")
    assert result["steps"] == []


def test_parse_pdf_bullets():
    raw = _make_pdf_text([
        "- Open application",
        "- Click Settings",
        "- Save changes",
    ])
    result = parse_test_case_bytes(raw, "test.pdf")
    assert len(result["steps"]) == 3


# --- DOCX tests ---

def test_parse_docx_paragraphs():
    raw = _make_docx_paragraphs([
        "1. Navigate to recipe page",
        "2. Click Create New",
        "3. Enter recipe name",
    ])
    result = parse_test_case_bytes(raw, "test.docx")
    assert len(result["steps"]) == 3
    assert result["steps"][0]["step_number"] == 1


def test_parse_docx_table():
    raw = _make_docx_table(
        ["#", "Description", "Expected Result", "Test Data"],
        [
            ["1", "Open recipe form", "Form loads", ""],
            ["2", "Enter material ID", "Field populated", "MAT-123"],
            ["3", "Click Save", "Record saved", ""],
        ],
    )
    result = parse_test_case_bytes(raw, "test.docx")
    assert len(result["steps"]) == 3
    assert result["steps"][0]["description"] == "Open recipe form"
    assert result["steps"][1]["expected_result"] == "Field populated"
    assert result["steps"][1]["test_data"] == "MAT-123"


def test_parse_docx_table_flexible_headers():
    raw = _make_docx_table(
        ["Step Number", "Action", "Expected"],
        [
            ["1", "Click Login", "Login form appears"],
            ["2", "Type password", "Field filled"],
        ],
    )
    result = parse_test_case_bytes(raw, "test.docx")
    assert len(result["steps"]) == 2
    assert result["steps"][0]["description"] == "Click Login"
    assert result["steps"][0]["expected_result"] == "Login form appears"


def test_parse_docx_empty():
    doc = DocxDocument()
    buf = io.BytesIO()
    doc.save(buf)
    result = parse_test_case_bytes(buf.getvalue(), "empty.docx")
    assert result["steps"] == []


def test_parse_bytes_fallback_to_text():
    """Non-PDF/DOCX files fall back to text parsing."""
    text = b"1. Click Login\n2. Enter password"
    result = parse_test_case_bytes(text, "test.txt")
    assert len(result["steps"]) == 2


def test_upload_endpoint_docx():
    from fastapi.testclient import TestClient
    from backend.main import app

    raw = _make_docx_table(
        ["Description", "Expected Result"],
        [["Open browser", "Browser opens"], ["Navigate to PKM", "Page loads"]],
    )
    client = TestClient(app)
    r = client.post(
        "/test-cases/upload",
        files={"file": ("test.docx", raw, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 2
    assert data["source_file"] == "test.docx"
