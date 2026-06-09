"""REQ-573: PDF report content tweaks — Execution Summary on page 2 (before the per-step
Appendix), and each step labeled with the user's ORIGINAL editor text (not the compiled
intent). Skipped where fpdf/pdfplumber aren't installed (local dev); runs in the deploy
image / CI where they are."""

import io

import pytest

pytest.importorskip("fpdf")          # report generation needs fpdf
pdfplumber = pytest.importorskip("pdfplumber")  # text extraction for the assertions

from backend.evidence import EvidenceRecord, StepEvidence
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


def _pdf_and_pages(record):
    import pdfplumber
    pdf = generate_report(record)
    return pdf, pdfplumber.open(io.BytesIO(pdf))


def _long_url_record():
    import time
    url = ("https://docs.google.com/forms/d/e/1FAIpQLSexampleformid0000000"
           "000000000XYZ0123456789abcdefghij/viewform")
    rec = EvidenceRecord("07151560", "Demo survey", "script.txt")
    rec.add_step_evidence(
        {"step_number": 1, "intent": "navigate({url})", "user_text": f"1. Navigate to {url}",
         "action_type": "navigate", "target": url, "expected_result": ""},
        {"status": "done", "started_at": time.time(), "finished_at": time.time() + 2.4, "evidence": {}})
    rec.finalize()
    return rec, url


def test_req576_nothing_overflows_the_page():
    """REQ-576: a long URL must NOT spill past the printable area. The fpdf default right
    margin is 10mm (~28.3pt); assert no char bleeds into that margin."""
    rec, _ = _long_url_record()
    _, doc = _pdf_and_pages(rec)
    with doc as p:
        for page in p.pages:
            printable_right = page.width - 28  # page width minus the ~10mm right margin
            over = [(round(c["x1"], 1), c["text"]) for c in page.chars if c["x1"] > printable_right]
            assert not over, f"{len(over)} char(s) past the printable area: {over[:3]}"


def test_req576_meta_table_long_title_and_source_no_overflow():
    """REQ-576 v2 regression: the PAGE-1 meta table ("Test Case" = a long title,
    "Source File" = a long form URL) must NOT overflow. v1 wrapped only the per-step rows;
    the meta table used a non-wrapping cell() and fpdf doesn't clip, so the form URL ran
    ~241pt off the right edge of page 1. Long title AND long source_file here so the bug
    would reproduce without the _meta_table wrap fix."""
    long_title = ("Demo Towards an AI-driven Path to Automated Regulatory Survey "
                  "Completion for Demo Pharma QA Validation")
    long_source = ("https://docs.google.com/forms/d/e/1FAIpQLSd-VeryLongFormIdentifier"
                   "ThatGoesOnAndOnAndOn1234567890/viewform?usp=sf_link&entry=foobar")
    rec = EvidenceRecord("07151560", long_title, long_source)
    rec.add_step_evidence(
        {"step_number": 1, "intent": "navigate(...)", "user_text": "Open the form",
         "action_type": "navigate", "target": "", "expected_result": ""},
        {"status": "done", "evidence": {}})
    rec.finalize()
    _, doc = _pdf_and_pages(rec)
    with doc as p:
        first = p.pages[0]  # the title/meta page
        printable_right = first.width - 28
        over = [(round(c["x1"], 1), c["text"]) for c in first.chars if c["x1"] > printable_right]
        assert not over, f"page-1 meta table overflow: {len(over)} char(s) past margin: {over[:5]}"


def test_req576_v3_everything_fits_all_fields_maxed():
    """REQ-576 v3: NOTHING overflows the page on ANY page, with EVERY field pathologically
    long across multiple steps — a failed step with a long error (the error row used a
    non-wrapping cell() and ran ~1320pt off-page), a HITL step (same non-wrapping bug), and
    long title/target/value/expected/URLs incl. an unbreakable token. This is the
    'just make sure everything fits in the PDF' guarantee."""
    import time
    LONG = ("ClickTheRarelyRadioButtonForTheDEMOQuestionAboutHowOftenYouReference"
            "ArchitectureDocumentationDuringYourDailyWorkAtAlphaPharmaQualityAssurance")
    URL = ("https://docs.google.com/forms/d/e/1FAIpQLSexampleformid0000000000000000"
           "0000000000000000000/viewform?usp=sf_link&entry.123456789=foobarbaz")
    rec = EvidenceRecord("f07f223b", "Demo Towards an AI-driven Path to Automated Regulatory "
                         "Survey Completion for Demo Pharma QA Validation Project 2026", URL)
    cases = [("failed", "navigate failed: " + LONG + " timeout 15000ms at " + URL + " " + "x" * 150, None),
             ("done", None, "user took over: " + LONG),
             ("done", None, None)]
    for i, (st, err, hitl) in enumerate(cases, 1):
        s = StepEvidence(i)
        s.user_text = f"{i}. " + LONG + " " + URL
        s.action_type = "click"
        s.target = URL + "#" + LONG
        s.value = LONG + " " + URL
        s.expected_result = "Expected " + LONG + " " + URL
        s.actual_status = st
        s.error = err
        s.hitl_intervention = hitl
        s.started_at = time.time()
        s.finished_at = time.time() + 3.4
        s.screenshot_hashes = {"before": "a" * 64, "after": "b" * 64}
        rec.steps.append(s)
    rec.finalize()
    _, doc = _pdf_and_pages(rec)
    with doc as p:
        all_text = []
        for pi, page in enumerate(p.pages, 1):
            printable_right = page.width - 28
            # STRICT: no slack — the _fit safety margin must keep even the ellipsis fully
            # inside the margin, so a 1-2pt bleed (the exact bug) would FAIL this assertion.
            over = [(round(c["x1"], 1), c["text"]) for c in page.chars if c["x1"] > printable_right]
            assert not over, f"page {pi}: {len(over)} char(s) past the margin: {over[:5]}"
            all_text.append(page.extract_text() or "")
    # REQ-581: long step headings are now WRAPPED in full (not ellipsized) — assert none end
    # with "..." (full text shown) and the page still doesn't overflow (checked above).
    txt = "\n".join(all_text)
    step_headings = [l for l in txt.splitlines() if l.startswith("Step ")]
    assert step_headings, "expected per-step headings in the appendix"
    assert not any(t.rstrip().endswith("...") for t in step_headings), \
        "REQ-581: step headings show the full instruction wrapped, not an ellipsis"


def test_req576_empty_rows_omitted_no_na_filler():
    """TC-REQ-576-04: a step with no target/value/expected omits those rows entirely — no
    'N/A' filler in the appendix, and those row labels are absent."""
    rec = EvidenceRecord("r", "T", "f.csv")
    rec.add_step_evidence(
        {"step_number": 1, "intent": "wait(...)", "user_text": "Wait for the page to load",
         "action_type": "wait", "target": "", "value": None, "expected_result": ""},
        {"status": "done", "evidence": {}})
    rec.finalize()
    _, doc = _pdf_and_pages(rec)
    with doc as p:
        txt = "\n".join((pg.extract_text() or "") for pg in p.pages)
    appendix = txt.split("Appendix", 1)[1]
    assert "N/A" not in appendix
    assert "Target" not in appendix and "Expected" not in appendix and "Value" not in appendix


def test_req581_full_instruction_wrapped_not_ellipsized():
    """REQ-581: the step heading shows the user's FULL instruction WRAPPED (no '...'), and the
    full URL still appears. (Was REQ-576's ellipsized one-line title.)"""
    import re
    rec, url = _long_url_record()  # user_text = "1. Navigate to <long url>"
    _, doc = _pdf_and_pages(rec)
    with doc as p:
        txt = "\n".join((pg.extract_text() or "") for pg in p.pages)
    ntxt = re.sub(r"\s+", " ", txt)
    assert "1. Navigate to" in ntxt                    # full instruction text present
    assert "viewform" in txt                           # full URL preserved
    headings = [l for l in txt.splitlines() if l.startswith("Step 1")]
    assert headings and not headings[0].rstrip().endswith("..."), "heading is full text, not ellipsized"


def test_req581_no_action_row():
    """REQ-581: the per-step section has NO 'Action' row (it was step_text[:40], truncated and
    redundant), and the full instruction is shown instead."""
    import re
    instr = ('In the "Clear form?" modal dialog, click the "Clear form" button (the modal has '
             'two buttons, "Cancel" and "Clear form") then verify the form resets to empty.')
    rec = EvidenceRecord("r", "T", "f.csv")
    rec.add_step_evidence(
        {"step_number": 4, "intent": "click(...)", "user_text": instr,
         "action_type": instr[:40], "target": "", "value": None, "expected_result": ""},
        {"status": "done", "evidence": {}})
    rec.finalize()
    _, doc = _pdf_and_pages(rec)
    with doc as p:
        txt = "\n".join((pg.extract_text() or "") for pg in p.pages)
    appendix = txt.split("Appendix", 1)[1]
    # the truncated "Action" ROW is gone — check for the row LABEL specifically (not a bare
    # substring, which a user instruction could legitimately contain)
    assert not any(l.strip().startswith("Action") for l in appendix.splitlines()), \
        "no 'Action' row label should remain"
    assert re.sub(r"\s+", " ", instr) in re.sub(r"\s+", " ", txt)   # full instruction present


def test_req576_real_duration_not_zero():
    """REQ-576: duration reflects started->finished, not 0ms."""
    rec, _ = _long_url_record()
    _, doc = _pdf_and_pages(rec)
    with doc as p:
        txt = "\n".join((pg.extract_text() or "") for pg in p.pages)
    assert "2.4s" in txt and "0ms" not in txt
