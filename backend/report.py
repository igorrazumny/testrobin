"""TestRobin PDF Report Generator - ALCOA+ compliant evidence documents."""

import base64
import logging
import os
import tempfile
from datetime import datetime, timezone

from fpdf import FPDF

from backend.evidence import EvidenceRecord

logger = logging.getLogger("testrobin")

# DejaVu Sans font paths (Debian/Ubuntu package: fonts-dejavu-core)
_FONT_PATHS = {
    "": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "B": "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
}
_HAS_UNICODE = os.path.isfile(_FONT_PATHS[""])
_F = "DejaVu" if _HAS_UNICODE else "Helvetica"

STATUS_COLORS = {
    "done": (25, 135, 84), "passed": (25, 135, 84),
    "failed": (220, 53, 69), "error": (220, 53, 69),
    "element_not_found": (220, 53, 69),
    "skipped": (108, 117, 125), "pending": (108, 117, 125),
}


def _s(text):
    """Make text safe for PDF output."""
    if not text:
        return ""
    text = str(text)
    if _HAS_UNICODE:
        return text
    return text.encode("latin-1", errors="replace").decode("latin-1")


class TestRobinPDF(FPDF):
    def __init__(self, record: EvidenceRecord):
        super().__init__()
        self.record = record
        if _HAS_UNICODE:
            for style, path in _FONT_PATHS.items():
                if os.path.isfile(path):
                    self.add_font("DejaVu", style, path, uni=True)

    def header(self):
        self.set_font(_F, "B", 9)
        self.set_text_color(120, 120, 120)
        self.cell(0, 8, "TestRobin - Test Execution Evidence Report", align="L")
        self.cell(0, 8, self.record.run_id[:8], align="R", new_x="LMARGIN", new_y="NEXT")
        self.line(10, self.get_y(), 200, self.get_y())
        self.ln(4)

    def footer(self):
        self.set_y(-20)
        self.set_font(_F, "", 7)
        self.set_text_color(150, 150, 150)
        self.cell(0, 5, f"Page {self.page_no()}/{{nb}}", align="C", new_x="LMARGIN", new_y="NEXT")
        self.cell(0, 5, "ALCOA+: Attributable, Legible, Contemporaneous, Original, "
                  "Accurate - Complete, Consistent, Enduring, Available", align="C")


def generate_report(record: EvidenceRecord) -> bytes:
    pdf = TestRobinPDF(record)
    pdf.alias_nb_pages()
    pdf.set_auto_page_break(auto=True, margin=25)

    # Title page
    pdf.add_page()
    pdf.ln(40)
    pdf.set_font(_F, "B", 24)
    pdf.set_text_color(0, 0, 0)
    pdf.cell(0, 12, "Test Execution", align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 12, "Evidence Report", align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(20)
    _meta_table(pdf, record)

    # REQ-573: Execution Summary on page 2 (was at the end) — the reader sees the verdict
    # up front; the detailed per-step evidence becomes an appendix below.
    pdf.add_page()
    pdf.set_font(_F, "B", 16)
    pdf.set_text_color(0, 0, 0)
    pdf.cell(0, 10, "Execution Summary", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    _execution_overview(pdf, record)   # REQ-582: verbal overview of the whole test set
    _summary_table(pdf, record)

    # REQ-573: Appendix — per-step evidence (text + before/after screenshots), labeled with
    # the user's ORIGINAL step text.
    pdf.add_page()
    pdf.set_font(_F, "B", 16)
    pdf.set_text_color(0, 0, 0)
    pdf.cell(0, 10, "Appendix: Step-by-Step Evidence", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    for step in record.steps:
        _step_section(pdf, step)
    return bytes(pdf.output())


def _row(pdf, col_w, label, value, bold_val=False, wrap=False):
    """Render a single table row (label | value). REQ-576: wrap=True wraps a long value
    (e.g. a URL) across lines via multi_cell instead of letting it overflow/clip, and the
    label cell is drawn to the full wrapped height so the borders line up."""
    fs = 9 if col_w[0] < 45 else 10
    lh = 7 if col_w[0] < 45 else 8
    value = _s(value)
    if not wrap:
        pdf.set_font(_F, "B", fs)
        pdf.set_fill_color(240, 240, 240)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(col_w[0], lh, label, border=1, fill=True)
        pdf.set_font(_F, "B" if bold_val else "", fs)
        pdf.cell(col_w[1], lh, value, border=1, new_x="LMARGIN", new_y="NEXT")
        return
    x0, y0 = pdf.get_x(), pdf.get_y()
    pdf.set_font(_F, "", fs)
    lines = pdf.multi_cell(col_w[1], lh, value, border=0, dry_run=True, output="LINES")
    n = max(1, len(lines))
    pdf.set_font(_F, "B", fs)
    pdf.set_fill_color(240, 240, 240)
    pdf.set_text_color(0, 0, 0)
    pdf.set_xy(x0, y0)
    pdf.cell(col_w[0], lh * n, label, border=1, fill=True)
    pdf.set_font(_F, "", fs)
    pdf.set_xy(x0 + col_w[0], y0)
    pdf.multi_cell(col_w[1], lh, value, border=1, new_x="LMARGIN", new_y="NEXT")
    pdf.set_xy(x0, y0 + lh * n)


def _meta_table(pdf, record):
    cw = [45, 120]
    # REQ-576 v2: "Test Case" (title) and "Source File" (the form URL) can be long single-line
    # strings; a non-wrapping cell() does NOT clip in fpdf, so they used to run off the right
    # edge of page 1 (the form URL spilled ~241pt over). WRAP those two; the short rows
    # (Run ID, Executed By, timestamps) stay single-line.
    for label, value, wrap in [
        ("Test Case", record.title, True), ("Source File", record.source_file, True),
        ("Run ID", record.run_id, False), ("Executed By", record.executed_by, False),
        ("Started", _fmt_ts(record.created_at), False),
        ("Completed", _fmt_ts(record.finished_at), False),
    ]:
        _row(pdf, cw, label, value if value else "N/A", wrap=wrap)


def _step_section(pdf, step):
    pdf.set_font(_F, "B", 12)
    # REQ-573: heading = the user's ORIGINAL text (user_text), falling back to the compiled
    # intent. REQ-581: WRAP the FULL instruction with multi_cell (was REQ-576 _fit-ellipsized
    # to one line, which cut a long step mid-sentence). The full text is what a Pharma auditor
    # needs; multi_cell wraps across lines so it never overflows the page.
    _label = getattr(step, "user_text", "") or step.intent or "Unknown"
    heading = _s(f"Step {step.step_number}: {_label}")
    # REQ-581: the heading now WRAPS to multiple lines — estimate its rendered height (dry-run
    # line count) and start a NEW page if the heading plus a little of its detail wouldn't fit,
    # so a step isn't orphaned with its heading split awkwardly at the very bottom of a page.
    n_lines = max(1, len(pdf.multi_cell(0, 8, heading, dry_run=True, output="LINES")))
    if pdf.get_y() + n_lines * 8 + 30 > pdf.h - pdf.b_margin:
        pdf.add_page()
    pdf.set_text_color(0, 0, 0)
    pdf.multi_cell(0, 8, heading, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)

    cw = [40, 125]
    # REQ-576: long fields (target/URL, expected) WRAP so they never truncate mid-URL or
    # overflow. Skip rows that have no real value (no "N/A" noise).
    # REQ-581: the "Action" row is GONE — in agent mode action_type was step_text[:40] (the
    # instruction cut to 40 chars), redundant with the heading and visibly cut mid-word.
    if step.target:
        _row(pdf, cw, "Target", step.target, wrap=True)
    if step.value:
        _row(pdf, cw, "Value", str(step.value), wrap=True)
    if step.expected_result:
        _row(pdf, cw, "Expected", step.expected_result, wrap=True)

    # Status row with color
    pdf.set_font(_F, "B", 9)
    pdf.set_fill_color(240, 240, 240)
    pdf.set_text_color(0, 0, 0)
    pdf.cell(cw[0], 7, "Status", border=1, fill=True)
    r, g, b = STATUS_COLORS.get(step.actual_status, (0, 0, 0))
    pdf.set_text_color(r, g, b)
    pdf.set_font(_F, "B", 9)
    pdf.cell(cw[1], 7, _s(step.actual_status), border=1, new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    _row(pdf, cw, "Duration", _fmt_dur(step.started_at, step.finished_at))

    if step.error:
        pdf.set_font(_F, "", 8)
        pdf.set_text_color(220, 53, 69)
        # REQ-576 v3: WRAP — a failed-step error message (often a long URL/timeout string) used
        # to run off the right edge with a non-wrapping cell(). multi_cell wraps to the margin.
        pdf.multi_cell(0, 6, _s(f"Error: {step.error}"), new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)

    for label, shot, key in [("Before:", step.before_screenshot, "before"),
                              ("After:", step.after_screenshot, "after")]:
        if shot:
            pdf.ln(2)
            pdf.set_font(_F, "B", 9)
            pdf.cell(0, 5, label, new_x="LMARGIN", new_y="NEXT")
            _screenshot(pdf, shot, step.screenshot_hashes.get(key, ""))

    if step.hitl_intervention:
        pdf.set_font(_F, "", 8)
        pdf.set_text_color(102, 77, 3)
        # REQ-576 v3: WRAP (same reason as the error row above).
        pdf.multi_cell(0, 6, _s(f"HITL: {step.hitl_intervention}"), new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
    pdf.ln(6)


def _execution_overview(pdf, record):
    """REQ-582: the VERBAL OVERVIEW of the whole test set, rendered above the counts table.
    Uses the stored record.execution_summary (set at finalize — a model-written narrative or
    the deterministic fallback). NEVER blank: for an old/empty record it computes the same
    deterministic fallback inline. report.py stays a PURE renderer — it never calls a model."""
    text = (getattr(record, "execution_summary", "") or "").strip()
    if not text:
        # NOTE: this inline fallback duplicates EvidenceRecord._fallback_summary /
        # _status_counts (same status buckets). It exists only for old/empty records (normal
        # records carry execution_summary from finalize). Keep the buckets here in sync with
        # evidence.EvidenceRecord._status_counts if either changes.
        total = len(record.steps)
        passed = sum(1 for s in record.steps if s.actual_status in ("done", "passed"))
        failed = sum(1 for s in record.steps if s.actual_status in ("failed", "element_not_found"))
        errors = sum(1 for s in record.steps if s.actual_status == "error")
        skipped = sum(1 for s in record.steps if s.actual_status == "skipped")
        text = (f"Executed {total} step{'s' if total != 1 else ''}: {passed} passed, "
                f"{failed} failed, {errors} errored, {skipped} skipped. "
                f"Overall status: {record.overall_status}.")
    pdf.set_font(_F, "", 10)
    pdf.set_text_color(0, 0, 0)
    pdf.multi_cell(0, 6, _s(text), new_x="LMARGIN", new_y="NEXT")  # wraps; never overflows
    pdf.ln(3)


def _summary_table(pdf, record):
    total = len(record.steps)
    passed = sum(1 for s in record.steps if s.actual_status in ("done", "passed"))
    failed = sum(1 for s in record.steps if s.actual_status in ("failed", "element_not_found"))
    errors = sum(1 for s in record.steps if s.actual_status == "error")
    skipped = sum(1 for s in record.steps if s.actual_status == "skipped")
    cw = [45, 30]
    for label, value in [("Overall Status", _s(record.overall_status.upper())),
                          ("Total Steps", str(total)), ("Passed", str(passed)),
                          ("Failed", str(failed)), ("Errors", str(errors)),
                          ("Skipped", str(skipped))]:
        _row(pdf, cw, label, value)


def _screenshot(pdf, data_url, sha_hash):
    if not data_url or "," not in data_url:
        pdf.set_font(_F, "", 8)
        pdf.cell(0, 5, "(screenshot unavailable)", new_x="LMARGIN", new_y="NEXT")
        return
    try:
        img_bytes = base64.b64decode(data_url.split(",", 1)[1])
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp.write(img_bytes)
            tmp_path = tmp.name
        if pdf.get_y() > 170:
            pdf.add_page()
        pdf.image(tmp_path, w=170)
        os.unlink(tmp_path)
    except Exception as e:
        pdf.set_font(_F, "", 8)
        pdf.cell(0, 5, _s(f"(screenshot error: {e})"), new_x="LMARGIN", new_y="NEXT")
        return
    if sha_hash:
        pdf.set_font(_F, "", 6)
        pdf.set_text_color(150, 150, 150)
        pdf.cell(0, 4, f"SHA-256: {sha_hash}", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)


def _fmt_ts(ts):
    if not ts:
        return "N/A"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _fmt_dur(start, end):
    if not start or not end:
        return "N/A"
    d = end - start
    return f"{d * 1000:.0f}ms" if d < 1 else f"{d:.1f}s"
