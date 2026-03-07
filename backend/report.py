"""TestRobin DOCX Report Generator — ALCOA+ compliant evidence documents."""

import base64
import io
import logging
from datetime import datetime, timezone

from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH

from backend.evidence import EvidenceRecord

logger = logging.getLogger("testrobin")

STATUS_COLORS = {
    "done": RGBColor(0x19, 0x87, 0x54),      # green
    "passed": RGBColor(0x19, 0x87, 0x54),
    "failed": RGBColor(0xDC, 0x35, 0x45),     # red
    "error": RGBColor(0xDC, 0x35, 0x45),
    "element_not_found": RGBColor(0xDC, 0x35, 0x45),
    "skipped": RGBColor(0x6C, 0x75, 0x7D),    # gray
    "pending": RGBColor(0x6C, 0x75, 0x7D),
}


def generate_report(record: EvidenceRecord) -> bytes:
    """Generate an ALCOA+ compliant DOCX evidence report.

    Returns the DOCX file as bytes.
    """
    doc = Document()

    # --- Title page ---
    title = doc.add_heading("Test Execution Evidence Report", level=0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER

    doc.add_paragraph("")
    _add_meta_table(doc, record)
    doc.add_page_break()

    # --- Step evidence ---
    doc.add_heading("Step-by-Step Evidence", level=1)

    for step_ev in record.steps:
        _add_step_section(doc, step_ev)

    # --- Summary ---
    doc.add_page_break()
    doc.add_heading("Execution Summary", level=1)
    _add_summary_table(doc, record)

    # --- ALCOA+ footer ---
    doc.add_paragraph("")
    footer = doc.add_paragraph()
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = footer.add_run("ALCOA+ Compliance: Attributable, Legible, Contemporaneous, "
                         "Original, Accurate — Complete, Consistent, Enduring, Available")
    run.font.size = Pt(8)
    run.font.color.rgb = RGBColor(0x99, 0x99, 0x99)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _add_meta_table(doc: Document, record: EvidenceRecord):
    """Add metadata table with test case info."""
    table = doc.add_table(rows=6, cols=2)
    table.style = "Table Grid"

    rows = [
        ("Test Case", record.title),
        ("Source File", record.source_file),
        ("Run ID", record.run_id),
        ("Executed By", record.executed_by),
        ("Started", _format_ts(record.created_at)),
        ("Completed", _format_ts(record.finished_at)),
    ]
    for i, (label, value) in enumerate(rows):
        table.rows[i].cells[0].text = label
        table.rows[i].cells[1].text = str(value) if value else "N/A"
        # Bold labels
        for run in table.rows[i].cells[0].paragraphs[0].runs:
            run.bold = True


def _add_step_section(doc: Document, step_ev):
    """Add a section for one step with evidence."""
    intent = (step_ev.intent or "Unknown")[:80]
    heading = doc.add_heading(
        f"Step {step_ev.step_number}: {intent}", level=2
    )

    # Step details table
    table = doc.add_table(rows=5, cols=2)
    table.style = "Table Grid"

    details = [
        ("Action", f"{step_ev.action_type} → {step_ev.target}"),
        ("Value", str(step_ev.value) if step_ev.value else "N/A"),
        ("Expected Result", step_ev.expected_result or "N/A"),
        ("Actual Status", step_ev.actual_status),
        ("Duration", _format_duration(step_ev.started_at, step_ev.finished_at)),
    ]
    for i, (label, value) in enumerate(details):
        table.rows[i].cells[0].text = label
        table.rows[i].cells[1].text = value
        for run in table.rows[i].cells[0].paragraphs[0].runs:
            run.bold = True

    # Color the status cell
    status_para = table.rows[3].cells[1].paragraphs[0]
    if status_para.runs:
        color = STATUS_COLORS.get(step_ev.actual_status, RGBColor(0, 0, 0))
        status_para.runs[0].font.color.rgb = color

    # Error message
    if step_ev.error:
        p = doc.add_paragraph()
        run = p.add_run(f"Error: {step_ev.error}")
        run.font.color.rgb = RGBColor(0xDC, 0x35, 0x45)
        run.font.size = Pt(9)

    # Screenshots
    if step_ev.before_screenshot:
        doc.add_paragraph("Before:", style="Intense Quote")
        _embed_screenshot(doc, step_ev.before_screenshot,
                          step_ev.screenshot_hashes.get("before", ""))

    if step_ev.after_screenshot:
        doc.add_paragraph("After:", style="Intense Quote")
        _embed_screenshot(doc, step_ev.after_screenshot,
                          step_ev.screenshot_hashes.get("after", ""))

    # HITL intervention
    if step_ev.hitl_intervention:
        p = doc.add_paragraph()
        run = p.add_run(f"HITL: {step_ev.hitl_intervention}")
        run.font.color.rgb = RGBColor(0x66, 0x4D, 0x03)

    doc.add_paragraph("")  # spacer


def _add_summary_table(doc: Document, record: EvidenceRecord):
    """Add overall summary table."""
    total = len(record.steps)
    passed = sum(1 for s in record.steps if s.actual_status in ("done", "passed"))
    failed = sum(1 for s in record.steps
                 if s.actual_status in ("failed", "element_not_found"))
    errors = sum(1 for s in record.steps if s.actual_status == "error")
    skipped = sum(1 for s in record.steps if s.actual_status == "skipped")

    table = doc.add_table(rows=6, cols=2)
    table.style = "Table Grid"

    rows = [
        ("Overall Status", record.overall_status.upper()),
        ("Total Steps", str(total)),
        ("Passed", str(passed)),
        ("Failed", str(failed)),
        ("Errors", str(errors)),
        ("Skipped", str(skipped)),
    ]
    for i, (label, value) in enumerate(rows):
        table.rows[i].cells[0].text = label
        table.rows[i].cells[1].text = value
        for run in table.rows[i].cells[0].paragraphs[0].runs:
            run.bold = True


def _embed_screenshot(doc: Document, data_url: str, sha_hash: str):
    """Embed a base64 screenshot image into the document."""
    if not data_url or "," not in data_url:
        doc.add_paragraph("(screenshot unavailable)")
        return

    raw = data_url.split(",", 1)[1]
    try:
        img_bytes = base64.b64decode(raw)
        img_stream = io.BytesIO(img_bytes)
        doc.add_picture(img_stream, width=Inches(5.5))
    except Exception as e:
        doc.add_paragraph(f"(screenshot decode error: {e})")
        return

    if sha_hash:
        p = doc.add_paragraph()
        run = p.add_run(f"SHA-256: {sha_hash}")
        run.font.size = Pt(7)
        run.font.color.rgb = RGBColor(0x99, 0x99, 0x99)


def _format_ts(ts) -> str:
    if not ts:
        return "N/A"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _format_duration(start, end) -> str:
    if not start or not end:
        return "N/A"
    d = end - start
    if d < 1:
        return f"{d * 1000:.0f}ms"
    return f"{d:.1f}s"
