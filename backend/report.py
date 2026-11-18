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
MAX_PICTURE_H = 236       # mm, the tallest picture that fits one page below the header with its caption and hash line
DEMO_EMAIL = "demo@testrobin.ai"
# An older record carries no capture metadata; the report says what it has and nothing about when (clause 4)
LEGACY_NOTE = "legacy capture metadata; capture times not recorded"
LEGACY_SINGLE = "After (legacy record with one picture, kept as the state after the step; no Before picture exists)"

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
    """Clause 2: the acceptance criterion when the script gives one, else 'as instructed'; an expectation
    TestRobin inferred is marked inferred, never shown as an approved criterion."""
    text = (step.expected_result or "").strip()
    if not text:
        return "as instructed"
    source = getattr(step, "criterion_source", "") or ""
    if source == "user":
        return text
    if source == "inferred":
        return f"inferred by TestRobin, not an approved criterion: {text}"
    return f"{text} (source not recorded)"


def observed(step):
    if step.step_summary and step.step_summary.strip():
        return step.step_summary.strip()
    if step.error:
        return str(step.error)
    return "Not recorded"


def _one_line(text, limit):
    """Clause 2 and 5: a bounded reference for the ledger and the exceptions; the step's section has the full text."""
    first = next((l.strip() for l in (text or "").splitlines() if l.strip()), text or "")
    return first if len(first) <= limit else first[:limit - 3].rstrip() + "..."


def observed_line(step, limit=160):
    """Clause 2: the ledger carries the observation in one line; the step's section has the full text."""
    return _one_line(observed(step), limit)


def did(step):
    """Clause 4: what TestRobin did, from the engine's list of the step's page actions. Typed text is never
    printed (clause 7); an older record without the list reads Not recorded."""
    acts = getattr(step, "actions_done", None)
    if acts is None:
        return "Not recorded"
    if not acts:
        return "no page action (a check of the page)" if result_word(step) != NOT_RUN else "nothing: not run"
    parts = []
    for a in acts:
        args = a.get("args") if isinstance(a.get("args"), dict) else {}
        tool = a.get("tool", "action")
        where = f" at ({args.get('x')}, {args.get('y')})" if args.get("x") is not None else ""
        what = ""
        if tool == "type_text":
            n = args.get("text_chars", len(args["text"]) if isinstance(args.get("text"), str) else None)
            what = f" ({n} characters typed)" if n is not None else ""
        elif tool == "navigate" and args.get("url"):
            what = f" {args['url']}"
        # clause 3 (amended 2026-11-08): every action with its result and its time
        parts.append(f"{tool}{what}{where} -> {a.get('result', '')} at {_iso(a.get('at'))}")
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
    if legacy:  # an older record: what it has is shown as it is, and what is unknown is said to be unknown
        if step.before_screenshot and step.after_screenshot:
            return [(f"Before ({LEGACY_NOTE})", step.before_screenshot, None), (f"After ({LEGACY_NOTE})", step.after_screenshot, None)]
        if step.before_screenshot:  # the engine of that time kept its one post-action picture under this slot
            return [(LEGACY_SINGLE, step.before_screenshot, None)]
        if step.after_screenshot:
            return [(f"After ({LEGACY_NOTE}; no Before picture exists)", step.after_screenshot, None)]
        return [("After", None, "no picture was recorded")]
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
    if not record.steps:  # nothing was executed, so nothing is evidenced
        return "incomplete, review required"
    for step in record.steps:
        if result_word(step) == NOT_RUN:
            continue
        if getattr(step, "capture_semantics", None) is None:  # an older run: no Before picture exists
            return "incomplete, review required"
        if any(shot is None for _, shot, _ in pictures(step)):
            return "incomplete, review required"
    return "complete"


def outcome(record):
    if getattr(record, "interrupted", None):  # REQ-481 clause 6: a run cut off by a stop is an execution error,
        return "EXECUTION ERROR"               # whatever the steps saved before the stop show
    if getattr(record, "unsaved_steps", None):  # REQ-481 clause 7a: fewer steps saved than the run counted: the
        return "INCONCLUSIVE"                    # outcome cannot be stated from the evidence
    words = [result_word(s) for s in record.steps]
    if not words:  # the run ended before its first step (the browser did not start, for example)
        return "EXECUTION ERROR"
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


def of_saved(record):
    """REQ-481 clauses 6 and 7a: whether this report is made from the steps that were saved of a run that had, or
    may have had, more: an interrupted run, or one whose saved steps are not all the run counted. Its report-level
    lines then speak of the saved steps and never of the run as a whole."""
    return bool(getattr(record, "interrupted", None) or getattr(record, "unsaved_steps", None))


def summary_sentence(record):
    c = counts(record)
    return (f"{len(record.steps)} {'saved ' if of_saved(record) else ''}steps: {c[PASSED]} passed, {c[FAILED]} failed, {c[ERROR]} execution errors, "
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


# --- the document ----------------------------------------------------------------------------------

class TestRobinPDF(FPDF):
    def __init__(self, record):
        super().__init__()
        self.record = record
        self.rid = report_id(record)
        if _HAS_UNICODE:
            for style, path in _FONT_PATHS.items():
                self.add_font("DejaVu", style, path, uni=True)

    def header(self):
        self.set_font(_F, "B", 9)
        self.set_text_color(120, 120, 120)
        self.cell(0, 8, "TestRobin - Test Execution Evidence Report", align="L")
        self.cell(0, 8, _s(self.record.title)[:60], align="R", new_x="LMARGIN", new_y="NEXT")
        self.line(10, self.get_y(), 200, self.get_y())
        self.ln(4)

    def footer(self):
        self.set_y(-15)
        self.set_font(_F, "", 7)
        self.set_text_color(130, 130, 130)
        self.cell(0, 5, f"Report {self.rid} - Run {self.record.run_id[:8]} - Page {self.page_no()}/{{nb}}", align="C")


# REQ-481 clause 7: said on the first page of a report whose run's evidence could not all be saved.
INCOMPLETE_NOTE = ("Evidence incomplete: a save of this run's evidence failed. "
                   "This report holds what was recorded; steps or pictures may be missing.")


INTERRUPTED_NOTE = ("Evidence incomplete: TestRobin stopped during the run. "
                    "This report holds the steps saved before it stopped.")


def generate_report(record: EvidenceRecord, incomplete: bool = False) -> bytes:
    """Two passes: the first learns the page of every step section for the ledger's page column. `incomplete`
    puts REQ-481's note on the first page; without it the document is byte for byte what it always was."""
    first = _render(record, {}, incomplete)
    return bytes(_render(record, first.step_pages, incomplete).output())


def _render(record, step_pages, incomplete=False):
    pdf = TestRobinPDF(record)
    pdf.step_pages = {}
    pdf.alias_nb_pages()
    pdf.set_auto_page_break(auto=True, margin=22)
    stamp = record.finished_at or record.created_at
    pdf.set_creation_date(datetime.fromtimestamp(float(stamp), timezone.utc))  # the same bytes every time
    _first_page(pdf, record, incomplete)
    _summary_page(pdf, record, step_pages)
    pdf.add_page()
    pdf.start_section("Step evidence")
    _heading(pdf, "Appendix: Step-by-Step Evidence", 16)
    for step in record.steps:
        _step_section(pdf, step)
    _legend(pdf)
    _manifest(pdf, record)
    return pdf


def _heading(pdf, text, size=16):
    pdf.set_font(_F, "B", size)
    pdf.set_text_color(0, 0, 0)
    pdf.multi_cell(0, size * 0.6, _s(text), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)


def _row(pdf, col_w, label, value, fs=9, lh=6, fill=True, bold_value=False):
    """A label | value row; the value wraps and the label cell is drawn to the same height."""
    x0, y0 = pdf.get_x(), pdf.get_y()
    value = _s(value)
    pdf.set_font(_F, "B" if bold_value else "", fs)
    n = max(1, len(pdf.multi_cell(col_w[1], lh, value, border=0, dry_run=True, output="LINES")))
    if y0 + lh * n > BOTTOM:
        pdf.add_page()
        x0, y0 = pdf.get_x(), pdf.get_y()
    pdf.set_font(_F, "B", fs)
    pdf.set_fill_color(240, 240, 240)
    pdf.set_text_color(0, 0, 0)
    pdf.set_xy(x0, y0)
    pdf.cell(col_w[0], lh * n, _s(label), border=1, fill=fill)
    pdf.set_font(_F, "B" if bold_value else "", fs)
    pdf.set_xy(x0 + col_w[0], y0)
    pdf.multi_cell(col_w[1], lh, value, border=1, new_x="LMARGIN", new_y="NEXT")
    pdf.set_xy(x0, y0 + lh * n)


def _first_page(pdf, record, incomplete=False):
    """Clause 1: the record, not a title."""
    pdf.add_page()
    pdf.start_section("Execution record")
    _heading(pdf, "Test Execution Evidence Report", 18)
    if incomplete:
        pdf.set_font(_F, "B", 10)
        pdf.set_text_color(*COLOURS[ERROR])
        note = INTERRUPTED_NOTE if getattr(record, "interrupted", None) else INCOMPLETE_NOTE
        if getattr(record, "unsaved_steps", None):   # clause 7a: say how many steps are not in this report
            missing, counted = record.unsaved_steps
            note += (" How many steps the run had is not recorded." if counted is None
                     else " The run counted {} steps and {} are saved here.".format(counted, len(record.steps)) if not missing
                     else " {} of the run's {} steps were not saved.".format(missing, counted))
        pdf.multi_cell(0, 5, note, new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.ln(2)
    demo = (getattr(record, "initiated_by", "") or "").lower() == DEMO_EMAIL
    if demo:
        pdf.set_font(_F, "", 9)
        pdf.set_text_color(133, 100, 4)
        pdf.multi_cell(0, 5, "Demonstration run by the shared live-demo account; no customer system or data "
                             "is involved.", new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(0, 0, 0)
        pdf.ln(2)
    cw = [50, 140]
    digest = script_sha256(record)
    rows = [
        ("Test case", record.title or "Not recorded"),
        ("Test case revision", f"script digest {digest[:16]}" if digest else "Not recorded"),
        ("Application under test", _or_not_recorded(getattr(record, "app_name", ""))),
        ("Application URL", _or_not_recorded(getattr(record, "app_url", ""))),
        ("Environment / version", "Not recorded"),
        ("Initiated by", "the shared live-demo account (demo@testrobin.ai)" if demo
         else _or_not_recorded(getattr(record, "initiated_by", ""))),
        ("Executed by", record.executed_by or "TestRobin automation"),
        ("Execution mode", {"headless": "TestRobin's own browser (headless)",
                            "extension": "the user's browser (TestRobin extension)"}.get(
            getattr(record, "mode", ""), "Not recorded")),
        ("Browser", _or_not_recorded(getattr(record, "browser", ""))),
        ("Started", _iso(record.created_at)),
        ("Completed", _iso(record.finished_at)),
        ("Duration", _duration(record.created_at, record.finished_at)),
        ("Run ID", record.run_id),
        ("Report ID", f"{report_id(pdf.record)} - generated from the record completed at {_iso(record.finished_at)}"),
    ]
    for label, value in rows:
        _row(pdf, cw, label, value)
    pdf.ln(6)
    word = outcome(record)
    c = counts(record)
    pdf.set_font(_F, "B", 22)
    r, g, b = COLOURS.get({"PASSED": PASSED, "FAILED": FAILED, "EXECUTION ERROR": ERROR}.get(word, INCONCLUSIVE),
                          (0, 0, 0))
    pdf.set_text_color(r, g, b)
    pdf.cell(0, 12, _s(word), new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.set_font(_F, "", 10)
    exceptions = len(record.steps) - c[PASSED]
    pdf.cell(0, 6, _s(f"{c[PASSED]} of {'the ' if of_saved(record) else ''}{len(record.steps)} "
                      f"{'saved ' if of_saved(record) else ''}steps passed; {exceptions} exception"
                      f"{'' if exceptions == 1 else 's'}."), new_x="LMARGIN", new_y="NEXT")
    if not record.steps:   # no saved step is not "no executed step" when the record is not the whole run
        pdf.cell(0, 6, "No step's evidence was saved." if of_saved(record)
                 else "No step was executed: the run ended before its first step.", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    # REQ-481 clause 7: one state on the page. A run whose evidence could not all be saved is incomplete,
    # whatever its pictures show; the test's result above is unchanged by it.
    _row(pdf, cw, "Evidence state", "incomplete, review required" if incomplete else evidence_state(record), bold_value=True)
    _row(pdf, cw, "Review state", "Review: not recorded in TestRobin")
    pdf.ln(4)
    pdf.set_font(_F, "", 8)
    pdf.set_text_color(90, 90, 90)
    pdf.multi_cell(0, 5, "For a handwritten reviewer's record (not captured by TestRobin):", new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.set_font(_F, "", 9)
    for line in ("Reviewed by: ______________________________    Date: ______________",
                 "Signature:   ______________________________    Comments: __________________________"):
        pdf.cell(0, 8, line, new_x="LMARGIN", new_y="NEXT")


def _summary_page(pdf, record, step_pages):
    """Clause 2: exceptions first, the deterministic sentence and counts, the ledger, the narrative."""
    pdf.add_page()
    pdf.start_section("Execution Summary")
    _heading(pdf, "Execution Summary", 16)
    pdf.set_font(_F, "B", 11)
    pdf.cell(0, 7, "Exceptions", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(_F, "", 9)
    exceptions = [s for s in record.steps if result_word(s) != PASSED]
    if not exceptions:
        pdf.cell(0, 6, "None.", new_x="LMARGIN", new_y="NEXT")
    for s in exceptions:
        pdf.multi_cell(0, 5, _s(f"E-{s.step_number}: step {s.step_number}, \"{_one_line(s.user_text or s.intent, 120)}\"; "
                                f"criterion: {_one_line(criterion(s), 120)}; observed: {observed_line(s)}; result: {result_word(s)}."),
                       new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.set_font(_F, "B", 11)
    pdf.cell(0, 7, "Summary", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(_F, "", 10)
    pdf.multi_cell(0, 6, _s(summary_sentence(record)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    _ledger(pdf, record, step_pages)
    pdf.ln(4)
    _execution_overview(pdf, record)


def _ledger(pdf, record, step_pages):
    cols = [("#", 8), ("Instruction", 50), ("Criterion", 28), ("Observed (automated observation)", 42),
            ("Result", 20), ("Method", 22), ("Time", 12), ("Page", 8)]
    lh, fs = 4.2, 7

    def header_row():
        pdf.set_font(_F, "B", fs)
        pdf.set_fill_color(240, 240, 240)
        pdf.set_text_color(0, 0, 0)
        for name, w in cols:
            pdf.cell(w, 6, _s(name), border=1, fill=True)
        pdf.ln(6)

    pdf.set_font(_F, "B", 11)
    pdf.cell(0, 7, "Execution ledger", new_x="LMARGIN", new_y="NEXT")
    header_row()
    for s in record.steps:
        word = result_word(s)
        page = step_pages.get(s.step_number)
        cells = [str(s.step_number), _one_line(s.user_text or s.intent or "", 120), _one_line(criterion(s), 120),
                 observed_line(s), word, method_words(s), _clock(s.finished_at or s.started_at),
                 f"p. {page}" if page else "p. --"]  # bounded references: a row always fits one page (clause 5)
        pdf.set_font(_F, "", fs)
        n = max(max(1, len(pdf.multi_cell(w, lh, _s(text), dry_run=True, output="LINES")))
                for (_, w), text in zip(cols, cells))
        if pdf.get_y() + lh * n > BOTTOM:
            pdf.add_page()
            header_row()
        x0, y0 = pdf.get_x(), pdf.get_y()
        for (_, w), text in zip(cols, cells):
            pdf.set_xy(x0, y0)
            if text == word:
                pdf.set_text_color(*COLOURS.get(word, (0, 0, 0)))
                pdf.set_font(_F, "B", fs)
            else:
                pdf.set_text_color(0, 0, 0)
                pdf.set_font(_F, "", fs)
            pdf.multi_cell(w, lh, _s(text), border=1, new_x="RIGHT", new_y="TOP", max_line_height=lh)
            x0 += w
        pdf.set_text_color(0, 0, 0)
        pdf.set_xy(pdf.l_margin, y0 + lh * n)
        # the borders: one rectangle per cell at the row's full height
        x = pdf.l_margin
        for _, w in cols:
            pdf.rect(x, y0, w, lh * n)
            x += w
    pdf.set_font(_F, "", 7)
    pdf.set_text_color(90, 90, 90)
    pdf.cell(0, 5, "Instruction, criterion and observation are shown in one line here; each step's section has the full text.",
             new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)


def _execution_overview(pdf, record):
    """REQ-582's narrative, labeled as TestRobin's and subordinate to the record (clause 2)."""
    text = (getattr(record, "execution_summary", "") or "").strip()
    if not text and hasattr(record, "_fallback_summary"):
        text = record._fallback_summary()
    pdf.set_font(_F, "B", 11)
    pdf.cell(0, 7, "Execution narrative", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(_F, "", 8)
    pdf.set_text_color(90, 90, 90)
    pdf.multi_cell(0, 5, "Written by TestRobin from its step observations; it does not change any result above.",
                   new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.set_font(_F, "", 10)
    pdf.multi_cell(0, 6, _s(text or ""), new_x="LMARGIN", new_y="NEXT")


def _picture_height(data_url, width=PICTURE_W):
    w, h = _png_size(data_url)
    return width * h / max(1, w)


def _fit(data_url):
    """(width, height) in mm: 120 mm wide by default; narrower only when the picture would otherwise be
    taller than one page (clause 5: a caption and its picture are never parted; the embedded picture
    keeps its full pixels, so the reader zooms)."""
    h = _picture_height(data_url)
    if h <= MAX_PICTURE_H:
        return PICTURE_W, h
    return PICTURE_W * MAX_PICTURE_H / h, MAX_PICTURE_H


def _block_height(pdf, caption, shot):
    """The height a caption and its picture (or its missing-note) take together."""
    if shot:
        w, h = _fit(shot)
        return 6 + h + 5 + (4 if w < PICTURE_W else 0)
    return 6 + 6


def _step_section(pdf, step):
    """Clause 4 and 5: one section per step, caption and picture never parted."""
    word = result_word(step)
    label = step.user_text or step.intent or "Unknown"
    heading = _s(f"Step {step.step_number}: {label}")
    pdf.set_font(_F, "B", 12)
    n_lines = max(1, len(pdf.multi_cell(0, 7, heading, dry_run=True, output="LINES")))
    rows = [("What TestRobin did", did(step)), ("Criterion", criterion(step)),
            ("Observed", observed(step)), ("Method", method_words(step)),
            ("Result", word), ("Started", _iso(step.started_at)), ("Finished", _iso(step.finished_at)),
            ("Duration", _duration(step.started_at, step.finished_at))]
    if step.error:
        rows.append(("Error", str(step.error)))
    shots = pictures(step)
    if word != PASSED and step.marker_screenshot:
        shots.append(("Target overlay, derived image: where TestRobin aimed", step.marker_screenshot, None))
    table_h = sum(6 * max(1, len(pdf.multi_cell(140, 6, _s(v), dry_run=True, output="LINES"))) for _, v in rows)
    first_block = _block_height(pdf, *shots[0][:2]) if shots else 0
    if pdf.get_y() + n_lines * 7 + 3 + table_h + first_block > BOTTOM:
        pdf.add_page()
    pdf.step_pages[step.step_number] = pdf.page_no()
    pdf.start_section(f"Step {step.step_number}: {label[:50]}", level=1)
    pdf.set_font(_F, "B", 12)
    pdf.set_text_color(0, 0, 0)
    pdf.multi_cell(0, 7, heading, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    for key, value in rows:
        _row(pdf, [50, 140], key, value, bold_value=(key == "Result"))
    if word == NOT_RUN:
        pdf.set_font(_F, "", 9)
        pdf.cell(0, 6, "Not run: the step was not executed, so there is no evidence of it.", new_x="LMARGIN", new_y="NEXT")
    for caption, shot, note in shots:
        pdf.ln(2)
        if pdf.get_y() + _block_height(pdf, caption, shot) > BOTTOM:
            pdf.add_page()
            pdf.set_font(_F, "B", 10)
            pdf.cell(0, 6, _s(f"Step {step.step_number} (continued)"), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(_F, "B", 9)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, 5, _s(caption + ":"), new_x="LMARGIN", new_y="NEXT")
        if shot:
            _picture(pdf, shot)
        else:
            pdf.set_font(_F, "", 9)
            pdf.set_text_color(220, 53, 69)
            pdf.cell(0, 5, _s(note or "no picture"), new_x="LMARGIN", new_y="NEXT")
            pdf.set_text_color(0, 0, 0)
    pdf.ln(6)


def _picture(pdf, data_url):
    w, _h = _fit(data_url)
    try:
        img = io.BytesIO(base64.b64decode(data_url.split(",", 1)[1]))
        pdf.image(img, w=w)
    except Exception as exc:  # noqa: BLE001
        pdf.set_font(_F, "", 8)
        pdf.cell(0, 5, _s(f"(picture error: {exc})"), new_x="LMARGIN", new_y="NEXT")
        return
    pdf.set_font(_F, "", 6)
    pdf.set_text_color(130, 130, 130)
    pdf.cell(0, 4, f"SHA-256 {_sha(data_url)}", new_x="LMARGIN", new_y="NEXT")
    if w < PICTURE_W:
        pdf.cell(0, 4, "Shown at a reduced width so that it fits one page with its caption; the embedded picture keeps its full pixels.",
                 new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)


def _legend(pdf):
    pdf.add_page()
    pdf.start_section("Legend")
    _heading(pdf, "Legend", 14)
    pdf.set_font(_F, "", 9)
    for line in (
        f"{PASSED}: the criterion, or the instruction's intent, was met as verified.",
        f"{FAILED}: it was not met.",
        f"{ERROR}: TestRobin could not perform the step (no screenshot, a failed AI call).",
        f"{NOT_RUN}: the step was not executed (an earlier step failed, or the run was stopped).",
        f"{INCONCLUSIVE}: performed, not verified.",
        "Before: the page as captured before the step's first action. After: the page the result was assessed "
        "on. Checked: the page a checking step looked at. A missing picture is stated, never replaced.",
        "Method: how the result was established, as the engine recorded it; an automated visual assessment is "
        "TestRobin's own reading of the After picture, attributed as such.",
        "This report is execution evidence supporting the customer's validation process. It makes no claim of "
        "regulatory compliance; the review state is as recorded in TestRobin.",
        "ALCOA+: attributable (initiator, executor, version, configuration id), legible, contemporaneous (capture "
        "times), original (hashes in the manifest; the record kept with the run), accurate (the observation per "
        "step), complete, consistent, enduring and available (the manifest names where the originals are).",
    ):
        pdf.multi_cell(0, 5, _s(line), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)


def _manifest(pdf, record):
    pdf.add_page()
    pdf.start_section("Manifest")
    _heading(pdf, "Manifest", 14)
    cw = [50, 140]
    _row(pdf, cw, "TestRobin version", _or_not_recorded(getattr(record, "testrobin_version", "")))
    _row(pdf, cw, "Execution configuration", _or_not_recorded(getattr(record, "config_id", "")))
    _row(pdf, cw, "Record hash", record_hash(record) or "no evidence")
    _row(pdf, cw, "Original evidence", f"{APP_URL}/evidence/{record.run_id} (the record kept with the run)")
    pdf.ln(3)
    pdf.set_font(_F, "", 7)
    for name, digest, where in manifest_rows(record):
        pdf.multi_cell(0, 4, _s(f"{name}: SHA-256 {digest}  {where}"), new_x="LMARGIN", new_y="NEXT")
