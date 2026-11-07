"""REQ-573 (amended 2026-11-07): the PDF evidence report as a validation record.

What a validation lead gets: page 1 the record (test case and revision, application, who
initiated, what executed, when, the outcome, the evidence state, the review state); page 2 the
execution summary (exceptions first, the deterministic sentence and counts, the ledger of every
step with its result from the vocabulary, the narrative labeled as TestRobin's); then one section
per step with what TestRobin did, the criterion, the observation, the method, the times and the
pictures under their true labels (Before and After with capture times, Checked for a checking
step, a missing picture stated, an older run's single picture declared the after-state, the marker
only for a step that did not pass); a legend; the manifest of hashes. Captions never part from
their pictures; pictures are 120 mm wide; every page's footer carries the report id, the run id
and the page; bookmarks lead to every step. The report of a finished run is the same bytes every
time it is generated (REQ-582's narrative is part of the record once attached).
"""
import base64
import hashlib
import io
import os
import struct
from datetime import datetime, timezone

from fpdf import FPDF

from backend.evidence import EvidenceRecord

_FONT_PATHS = {
    "": "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "B": "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
}
_HAS_UNICODE = all(os.path.isfile(p) for p in _FONT_PATHS.values())
_F = "DejaVu" if _HAS_UNICODE else "Helvetica"

APP_URL = "https://app.testrobin.ai"
PICTURE_W = 120           # mm, clause 5: stacked, legible, zoomable (the original stays embedded)
TEXT_W = 190              # mm between the margins
BOTTOM = 297 - 22         # mm, the last line a block may end on (the footer is below)
DEMO_EMAIL = "demo@testrobin.ai"
CHANGE_DATE = "2026-11-07"

# clause 3: the vocabulary; (word, colour)
PASSED, FAILED, ERROR, NOT_RUN, INCONCLUSIVE = "Passed", "Failed", "Execution error", "Not run", "Inconclusive"
COLOURS = {PASSED: (25, 135, 84), FAILED: (220, 53, 69), ERROR: (220, 53, 69),
           NOT_RUN: (108, 117, 125), INCONCLUSIVE: (176, 110, 0)}
METHODS = {
    "agent_done_pass": "automated visual assessment by TestRobin",
    "agent_done_fail": "automated visual assessment by TestRobin",
    "agent_stuck": "TestRobin reported it could not continue",
    "optimistic_focus": "click performed; the focus is not visually verifiable (REQ-035)",
    "screenshot_timeout": "no screenshot from the browser",
    "ai_error": "the AI call failed",
    "aborted_by_user": "stopped by the user",
    "padded_skipped": "not run",
    "padded_passed": "not run",
}


def _s(text):
    """Text as the font can print it (latin-1 without the unicode font)."""
    text = "" if text is None else str(text)
    if _HAS_UNICODE:
        return text
    return text.encode("latin-1", errors="replace").decode("latin-1")


def _iso(ts):
    if not ts:
        return "Not recorded"
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")


def _clock(ts):
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%H:%M:%S") if ts else "-"


def _duration(a, b):
    if not a or not b:
        return "Not recorded"
    d = max(0.0, float(b) - float(a))
    return f"{d:.1f}s" if d < 60 else f"{int(d // 60)}m {d % 60:.0f}s"


def _or_not_recorded(value):
    return str(value).strip() if value and str(value).strip() else "Not recorded"


# --- what the record says ------------------------------------------------------------------------

def result_word(step):
    """Clause 3: Passed, Failed, Execution error, Not run or Inconclusive; never 'done'."""
    status = (step.actual_status or "").lower()
    method = step.verification_method or ""
    if getattr(step, "not_run", False) or status in ("skipped", "pending", "not_run"):
        return NOT_RUN
    if status == "error" or method in ("screenshot_timeout", "ai_error"):
        return ERROR
    if status in ("done", "passed"):
        return PASSED
    if status in ("failed", "element_not_found"):
        return FAILED
    return INCONCLUSIVE


def method_words(step):
    method = step.verification_method or ""
    return METHODS.get(method) or (method.replace("_", " ") if method else "Not recorded")


def criterion(step):
    """Clause 2: the acceptance criterion when the script gives one, else 'as instructed'."""
    return step.expected_result.strip() if step.expected_result and step.expected_result.strip() else "as instructed"


def observed(step):
    if step.step_summary and step.step_summary.strip():
        return step.step_summary.strip()
    if step.error:
        return str(step.error)
    return "Not recorded"


def did(step):
    """Clause 4: what TestRobin did, from the engine's list of the step's page actions."""
    acts = getattr(step, "actions_done", None) or []
    if not acts:
        return "no page action (a check of the page)" if result_word(step) != NOT_RUN else "nothing: not run"
    parts = []
    for a in acts:
        args = a.get("args") or {}
        tool = a.get("tool", "action")
        where = f" at ({args.get('x')}, {args.get('y')})" if args.get("x") is not None else ""
        what = f" '{args['text']}'" if tool == "type_text" and args.get("text") is not None else ""
        if tool == "navigate" and args.get("url"):
            what = f" {args['url']}"
        parts.append(f"{tool}{what}{where} -> {a.get('result', '')}")
    return "; ".join(parts)


def pictures(step):
    """Clause 4: [(caption, data_url or None, note)] for the step, under their true labels."""
    word = result_word(step)
    if word == NOT_RUN:
        return []
    legacy = getattr(step, "capture_semantics", None) is None
    missing = getattr(step, "missing", None)
    acts = getattr(step, "actions", None)
    out = []
    if legacy:
        shot = step.before_screenshot or step.after_screenshot
        out.append((f"After (recorded before {CHANGE_DATE} as the step's only picture; no Before picture exists)",
                    shot, None if shot else "no picture was recorded"))
        return out
    if acts == 0:
        out.append(("Checked" + (f" - captured {_iso(step.before_at)}" if step.before_at else ""),
                    step.before_screenshot, None if step.before_screenshot else f"no picture: {missing or 'not recorded'}"))
        return out
    out.append(("Before" + (f" - captured {_iso(step.before_at)}" if step.before_at else ""),
                step.before_screenshot, None if step.before_screenshot else f"no Before picture: {missing or 'not recorded'}"))
    out.append(("After" + (f" - captured {_iso(step.after_at)}" if step.after_at else ""),
                step.after_screenshot, None if step.after_screenshot else f"no After picture: {missing or 'not recorded'}"))
    return out


def evidence_state(record):
    """Clause 1: 'complete' when every run step has the pictures its meaning requires."""
    for step in record.steps:
        if result_word(step) == NOT_RUN:
            continue
        if getattr(step, "capture_semantics", None) is None:  # an older run: no Before picture exists
            return "incomplete, review required"
        if any(shot is None for _, shot, _ in pictures(step)):
            return "incomplete, review required"
    return "complete"


def outcome(record):
    words = [result_word(s) for s in record.steps]
    if not words:
        return "NO STEPS"
    if ERROR in words:
        return "EXECUTION ERROR"
    if FAILED in words:
        return "FAILED"
    if all(w == PASSED for w in words):
        return "PASSED"
    return "INCONCLUSIVE"


def counts(record):
    words = [result_word(s) for s in record.steps]
    return {w: words.count(w) for w in (PASSED, FAILED, ERROR, INCONCLUSIVE, NOT_RUN)}


def summary_sentence(record):
    c = counts(record)
    return (f"{len(record.steps)} steps: {c[PASSED]} passed, {c[FAILED]} failed, {c[ERROR]} execution errors, "
            f"{c[INCONCLUSIVE]} inconclusive, {c[NOT_RUN]} not run. Outcome: {outcome(record)}.")


def report_id(record):
    return f"TR-{record.run_id[:8]}-1"


def script_sha256(record):
    text = getattr(record, "script_text", "") or ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""


def manifest_rows(record):
    """Clause 6: every picture and the script with its full SHA-256 and the file it covers."""
    rows = []
    for s in record.steps:
        for phase, shot in (("before", s.before_screenshot), ("after", s.after_screenshot),
                            ("marker", s.marker_screenshot)):
            if shot:
                rows.append((f"Step {s.step_number} {phase}" + (" (derived image)" if phase == "marker" else ""),
                             s.screenshot_hashes.get(phase) or _sha(shot),
                             f"{APP_URL}/evidence/{record.run_id}/screenshots/{s.step_number}/{phase}"))
    if script_sha256(record):
        rows.append(("The script as run", script_sha256(record), "the record's script_text"))
    return rows


def record_hash(record):
    h = hashlib.sha256()
    for _, digest, _ in manifest_rows(record):
        h.update(digest.encode("ascii"))
    return h.hexdigest()


def _sha(data_url):
    try:
        return hashlib.sha256(base64.b64decode(data_url.split(",", 1)[1])).hexdigest()
    except Exception:  # noqa: BLE001
        return ""


def _png_size(data_url):
    """(width, height) in pixels from the PNG header, without decoding the picture."""
    try:
        head = base64.b64decode(data_url.split(",", 1)[1][:64])
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", head[16:24])
            return w, h
    except Exception:  # noqa: BLE001
        pass
    return 1280, 1024


# --- the document (the rendering of 2026-06, replaced by the next commit) ---------------------

import tempfile

STATUS_COLORS = {
    "done": (25, 135, 84), "passed": (25, 135, 84),
    "failed": (220, 53, 69), "error": (220, 53, 69),
    "element_not_found": (220, 53, 69),
    "skipped": (108, 117, 125), "pending": (108, 117, 125),
}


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
    the deterministic fallback). NEVER blank: for an old/empty record it reuses the record's OWN
    deterministic fallback (no duplicated bucketing here, so the counts can never drift from
    EvidenceRecord._status_counts). report.py stays a PURE renderer — _fallback_summary is pure
    string formatting on the record state, never a model call (single source of truth)."""
    text = (getattr(record, "execution_summary", "") or "").strip()
    if not text and hasattr(record, "_fallback_summary"):
        text = record._fallback_summary()
    pdf.set_font(_F, "", 10)
    pdf.set_text_color(0, 0, 0)
    pdf.multi_cell(0, 6, _s(text or ""), new_x="LMARGIN", new_y="NEXT")  # wraps; never overflows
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
