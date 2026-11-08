"""REQ-573 (amended 2026-11-07), clauses 1 to 3: the words of the record (backend/report.py helpers):
the result vocabulary per step, the outcome, the evidence state, the summary sentence."""
import base64
import io

from PIL import Image

from backend import report
from backend.evidence import EvidenceRecord

T0 = 1794087568.0


def _png(color, size=(64, 40)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


EMPTY, TYPED, PAGE, FAIL, MARK = _png("white"), _png("blue"), _png("green"), _png("red"), _png("yellow")


def test_the_vocabulary_outcome_and_evidence_state():
    from backend.tests.test_req573_report import _record
    rec = _record()
    assert [report.result_word(s) for s in rec.steps] == ["Passed", "Passed", "Failed", "Execution error", "Passed", "Not run"]
    assert report.outcome(rec) == "EXECUTION ERROR" and report.evidence_state(rec) == "incomplete, review required"
    assert report.summary_sentence(rec) == ("6 steps: 3 passed, 1 failed, 1 execution errors, 0 inconclusive, 1 not run. "
                                            "Outcome: EXECUTION ERROR.")
    clean = EvidenceRecord("r", "t", "s")
    clean.add_step_evidence({"step_number": 1, "user_text": "a"}, {"status": "done", "verification_method": "agent_done_pass",
                            "evidence": {"capture_semantics": 2, "actions": 0, "before_screenshot": PAGE, "before_at": T0}})
    clean.finalize()
    assert report.outcome(clean) == "PASSED" and report.evidence_state(clean) == "complete"
    stopped = EvidenceRecord("r", "t", "s")
    stopped.add_step_evidence({"step_number": 1, "user_text": "a"}, {"status": "done", "verification_method": "agent_done_pass",
                              "evidence": {"capture_semantics": 2, "actions": 1, "before_screenshot": PAGE, "after_screenshot": TYPED}})
    stopped.add_step_evidence({"step_number": 2, "user_text": "b"}, {"status": "skipped", "verification_method": "aborted_by_user",
                              "evidence": {"capture_semantics": 2, "actions": 0, "not_run": True}})
    stopped.finalize()
    assert report.outcome(stopped) == "INCONCLUSIVE"


