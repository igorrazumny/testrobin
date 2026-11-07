"""REQ-573 (amended 2026-11-07): the PDF evidence report as a validation record (backend/report.py).

A record with every kind of step is rendered and read back with pdfplumber: the first page, the
ledger and its vocabulary, the pictures under their true labels, captions never parted from their
pictures, the manifest, the footer, the bookmarks, and the same bytes every time.
"""
import base64
import io
import time

import pytest
from PIL import Image

pytest.importorskip("fpdf")
pdfplumber = pytest.importorskip("pdfplumber")

from backend import report
from backend.evidence import EvidenceRecord

T0 = 1794087568.0
ISO = report._iso  # the clock as the report prints it, ISO 8601 with the UTC offset


def _png(color, size=(640, 400)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


EMPTY, TYPED, PAGE, FAIL, MARK = _png("white"), _png("blue"), _png("green"), _png("red"), _png("yellow")


def _record(initiated_by="igor@example.com", script="Open https://www.selenium.dev/x\nType 'hello'\nCheck 'Done'"):
    rec = EvidenceRecord("1a8650e7-f806-4135-9bec-f7a2a5c3e153", "Fill the form and submit", "script",
                         initiated_by=initiated_by, mode="headless", config_id="c0ffee123456",
                         testrobin_version="2026.11.07", script_text=script,
                         app_name="Practice web form (Selenium)", app_url="https://www.selenium.dev/x")
    rec.browser = "Chromium 141.0.7390.37, viewport 1280x1024"
    rec.created_at = T0
    # 1: an acting step that passed, Before and After with times
    rec.add_step_evidence({"step_number": 1, "user_text": "Type 'hello' into the 'Textarea' field"},
                          {"status": "done", "started_at": T0, "finished_at": T0 + 3.1, "step_summary": "Entered hello.",
                           "verification_method": "agent_done_pass",
                           "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": EMPTY, "before_at": T0 + 0.2,
                                        "after_screenshot": TYPED, "after_at": T0 + 2.9, "marker_screenshot": MARK,
                                        "actions_done": [{"tool": "type_text", "args": {"x": 5, "y": 7, "text": "hello"},
                                                          "result": "done", "at": T0 + 1.0}]}})
    # 2: a checking step, one picture
    rec.add_step_evidence({"step_number": 2, "user_text": "Check that the page says 'Done'", "expected_result": "Done is shown"},
                          {"status": "done", "started_at": T0 + 3.2, "finished_at": T0 + 5.0, "step_summary": "The page says Done.",
                           "verification_method": "agent_done_pass",
                           "evidence": {"capture_semantics": 2, "actions": 0, "before_screenshot": PAGE, "before_at": T0 + 3.3}})
    # 3: a failed click with a marker and an error
    rec.add_step_evidence({"step_number": 3, "user_text": "Click 'Pay'"},
                          {"status": "failed", "started_at": T0 + 5.1, "finished_at": T0 + 9.0, "error": "no such button",
                           "step_summary": "There is no Pay button.", "verification_method": "agent_done_fail",
                           "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": PAGE, "before_at": T0 + 5.2,
                                        "after_screenshot": FAIL, "after_at": T0 + 8.5, "marker_screenshot": MARK,
                                        "actions_done": [{"tool": "click", "args": {"x": 1, "y": 2}, "result": "done", "at": T0 + 6.0}]}})
    # 4: the After picture is missing
    rec.add_step_evidence({"step_number": 4, "user_text": "Click 'Go'"},
                          {"status": "failed", "started_at": T0 + 9.1, "finished_at": T0 + 10.0, "verification_method": "screenshot_timeout",
                           "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": PAGE, "before_at": T0 + 9.2,
                                        "missing": "the browser returned no screenshot after click"}})
    # 5: an older record's single picture
    rec.add_step_evidence({"step_number": 5, "user_text": "Open https://old.example"},
                          {"status": "done", "started_at": T0 + 10.1, "finished_at": T0 + 11.0,
                           "evidence": {"before_screenshot": PAGE}})
    # 6: not run
    rec.add_step_evidence({"step_number": 6, "user_text": "Check that the page says 'Paid'"},
                          {"status": "skipped", "verification_method": "padded_skipped",
                           "evidence": {"capture_semantics": 2, "actions": 0, "not_run": True}})
    rec.finalize()
    rec.finished_at = T0 + 12.0
    rec.execution_summary = "The form was filled; the Pay button was missing."
    return rec


def _pdf(rec):
    data = report.generate_report(rec)
    return data, pdfplumber.open(io.BytesIO(data))


def _text(doc):
    return "\n".join((p.extract_text() or "") for p in doc.pages)


def test_the_first_page_is_the_record():
    data, doc = _pdf(_record())
    first = doc.pages[0].extract_text() or ""
    for needle in ("Test case Fill the form and submit", "Test case revision script digest",
                   "Application under test Practice web form (Selenium)", "Application URL https://www.selenium.dev/x",
                   "Environment / version Not recorded", "Initiated by igor@example.com",
                   "Executed by TestRobin automation, version 2026.11.07, configuration c0ffee123456",
                   "Execution mode TestRobin's own browser (headless)", "Browser Chromium 141.0.7390.37, viewport 1280x1024",
                   f"Started {ISO(T0)}", f"Completed {ISO(T0 + 12.0)}", "Duration 12.0s",
                   "Run ID 1a8650e7-f806-4135-9bec-f7a2a5c3e153", "Report ID TR-1a8650e7-1", "EXECUTION ERROR",
                   "3 of 6 steps passed; 3 exceptions.", "Evidence state incomplete, review required",
                   "Review state Review: not recorded in TestRobin", "handwritten reviewer's record (not captured by TestRobin)",
                   "Reviewed by:"):
        assert needle in first, needle
    assert "Demonstration run" not in first
    demo_first = _pdf(_record(initiated_by="demo@testrobin.ai"))[1].pages[0].extract_text()
    assert "Demonstration run by the shared live-demo account" in demo_first
    assert "Initiated by the shared live-demo account (demo@testrobin.ai)" in demo_first


def test_the_summary_page_lists_exceptions_first_then_the_ledger_then_the_narrative():
    data, doc = _pdf(_record())
    text = _text(doc)
    assert text.index("Exceptions") < text.index("Execution ledger") < text.index("Execution narrative") < text.index("Appendix")
    assert "E-3: step 3" in text and "E-4: step 4" in text and "E-6: step 6" in text and "E-1:" not in text
    assert "6 steps: 3 passed, 1 failed, 1 execution errors, 0 inconclusive, 1 not run. Outcome: EXECUTION ERROR." in text
    assert "Written by TestRobin from its step observations" in text
    assert "The form was filled; the Pay button was missing." in text
    for word in ("Passed", "Failed", "Execution error", "Not run"):
        assert word in text
    assert "\ndone\n" not in text and " done " not in text.replace("-> done", "")  # the vocabulary, never "done"
    assert "automated visual assessment by TestRobin" in text and "as instructed" in text and "Done is shown" in text


def test_pictures_carry_their_true_labels_and_a_missing_one_is_stated():
    data, doc = _pdf(_record())
    text = _text(doc)
    assert f"Before - captured {ISO(T0 + 0.2)}:" in text and f"After - captured {ISO(T0 + 2.9)}:" in text
    assert f"Checked - captured {ISO(T0 + 3.3)}:" in text
    assert "no After picture: the browser returned no screenshot after click" in text
    assert "After (recorded before 2026-11-07 as the step's only picture; no Before picture exists):" in text
    assert text.count("Target overlay, derived image: where TestRobin aimed") == 1  # step 3 only, not the passed step 1
    assert "Not run: the step was not executed, so there is no evidence of it." in text
    assert "What TestRobin did type_text (5 characters typed) at (5, 7) -> done" in text  # never the text itself (clause 7)
    assert "What TestRobin did no page action (a check of the page)" in text
    assert "SHA-256 " in text


def test_a_caption_is_never_parted_from_its_picture():
    data, doc = _pdf(_record())
    captions = ("Before - captured", "After - captured", "Checked - captured", "Target overlay", "After (recorded before")
    seen = 0
    for page in doc.pages:
        images = page.images
        for cap in captions:
            for hit in page.search(cap, regex=False):
                seen += 1
                below = [im for im in images if im["top"] >= hit["bottom"] - 1]
                assert below, f"{cap} on page {page.page_number} has no picture below it on that page"
                assert min(im["top"] for im in below) - hit["bottom"] < 20, f"{cap}: the picture is not right under it"
    assert seen == 8  # steps 1 and 3: Before and After; step 3's overlay; step 2 Checked; step 4 Before; step 5's older After


def test_the_manifest_names_every_picture_and_the_record_hash():
    rec = _record()
    data, doc = _pdf(rec)
    text = _text(doc)
    assert "Manifest" in text and "TestRobin version 2026.11.07" in text and "Execution configuration c0ffee123456" in text
    for s in rec.steps:
        for phase, digest in s.screenshot_hashes.items():
            assert digest in text.replace("\n", ""), (s.step_number, phase)
    assert report.record_hash(rec) in text.replace("\n", "")
    assert report.script_sha256(rec) in text.replace("\n", "")
    assert "https://app.testrobin.ai/evidence/1a8650e7-f806-4135-9bec-f7a2a5c3e153/screenshots/1/before" in text.replace("\n", "")
    assert "Step 3 marker (derived image)" in text
    assert "Part 11" not in text and "GAMP" not in text and "compliant" not in text.lower()


def test_the_footer_carries_the_report_and_run_ids_and_the_slogan_is_gone():
    data, doc = _pdf(_record())
    for page in doc.pages:
        t = page.extract_text() or ""
        assert f"Report TR-1a8650e7-1 - Run 1a8650e7 - Page {page.page_number}/{len(doc.pages)}" in t
    assert "Contemporaneous, Original" not in _text(doc)
    assert "ALCOA+: attributable" in _text(doc)  # the mapping, in the legend


def test_the_report_has_bookmarks_and_is_the_same_bytes_every_time():
    rec = _record()
    a = report.generate_report(rec)
    b = report.generate_report(rec)
    assert a == b and b"/Outlines" in a
    assert len(a) > 20000


def test_an_older_record_still_renders_with_not_recorded_fields():
    rec = EvidenceRecord("old", "Old run", "f.csv")
    rec.add_step_evidence({"step_number": 1, "user_text": "Open the form"},
                          {"status": "done", "started_at": time.time(), "finished_at": time.time() + 2,
                           "evidence": {"before_screenshot": PAGE}})
    rec.finalize()
    data, doc = _pdf(rec)
    text = _text(doc)
    assert "Initiated by Not recorded" in text and "Browser Not recorded" in text and "PASSED" in text
    assert "Evidence state incomplete, review required" in text  # an older run's single picture is not a Before/After pair
    assert "recorded before 2026-11-07 as the step's only picture" in text
