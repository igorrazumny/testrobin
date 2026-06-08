"""TestRobin Evidence Recorder — captures step-level execution evidence."""

import base64
import hashlib
import logging
import time

logger = logging.getLogger("testrobin")


class StepEvidence:
    """Evidence for a single executed step."""

    __slots__ = ("step_number", "intent", "user_text", "action_type", "target", "value",
                 "expected_result", "actual_status", "error",
                 "before_screenshot", "after_screenshot", "marker_screenshot",
                 "before_dom_summary", "after_dom_summary",
                 "started_at", "finished_at",
                 "screenshot_hashes", "hitl_intervention")

    def __init__(self, step_number: int):
        self.step_number = step_number
        self.intent = ""
        # REQ-573: the user's ORIGINAL step text from the script editor (carried as
        # user_text on the compiled step). The PDF report labels each step with this, not
        # the compiled intent / tool-call. Display-only; never the agent's instruction.
        self.user_text = ""
        self.action_type = ""
        self.target = ""
        self.value = None
        self.expected_result = ""
        self.actual_status = "pending"
        self.error = None
        self.before_screenshot = None  # base64 PNG data URL
        self.after_screenshot = None
        # REQ-420: "where the AI was targeting" — either REQ-052's live
        # Shadow-DOM marker-visible screenshot, or REQ-049's synthetic
        # red-dot overlay fallback. Single unified field for the dashboard.
        self.marker_screenshot = None
        self.before_dom_summary = None
        self.after_dom_summary = None
        self.started_at = None
        self.finished_at = None
        self.screenshot_hashes = {}  # {"before": sha256, "after": sha256}
        self.hitl_intervention = None  # None or {"decision": "confirm"/"skip"/"take_over"}

    def to_dict(self) -> dict:
        return {
            "step_number": self.step_number,
            "intent": self.intent,
            "user_text": self.user_text,
            "action_type": self.action_type,
            "target": self.target,
            "value": self.value,
            "expected_result": self.expected_result,
            "actual_status": self.actual_status,
            "error": self.error,
            "has_before_screenshot": self.before_screenshot is not None,
            "has_after_screenshot": self.after_screenshot is not None,
            "has_marker_screenshot": self.marker_screenshot is not None,
            "before_dom_summary": self.before_dom_summary,
            "after_dom_summary": self.after_dom_summary,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "screenshot_hashes": self.screenshot_hashes,
            "hitl_intervention": self.hitl_intervention,
        }


class EvidenceRecord:
    """Full evidence record for a test execution run."""

    def __init__(self, run_id: str, title: str, source_file: str):
        self.run_id = run_id
        self.title = title
        self.source_file = source_file
        self.created_at = time.time()
        self.finished_at = None
        self.executed_by = "TestRobin Agent v0.1.0"
        self.steps: list[StepEvidence] = []
        self.overall_status = "pending"

    def add_step_evidence(self, step: dict, result_data: dict) -> StepEvidence:
        """Record evidence for a completed step.

        Args:
            step: The compiled step that was executed.
            result_data: The action result from the extension (with evidence).
        """
        ev = StepEvidence(step.get("step_number", len(self.steps) + 1))
        ev.intent = step.get("intent", step.get("description", ""))
        # REQ-573: prefer the user's editor text for the report label (falls back to
        # description, then the compiled intent).
        ev.user_text = step.get("user_text") or step.get("description") or ev.intent
        ev.action_type = step.get("action_type", "")
        ev.target = step.get("target", "")
        ev.value = step.get("value")
        ev.expected_result = step.get("expected_result", "")
        ev.started_at = result_data.get("started_at", time.time())
        ev.finished_at = result_data.get("finished_at", time.time())

        status = result_data.get("status", "unknown")
        ev.actual_status = status
        ev.error = result_data.get("error")

        # Extract evidence from extension response
        evidence = result_data.get("evidence", {})
        ev.before_screenshot = evidence.get("before_screenshot")
        ev.after_screenshot = evidence.get("after_screenshot")
        # REQ-420: marker_screenshot — preferred source is REQ-052's live
        # marker-visible screenshot (set by orchestrator from
        # cr["last_screenshot_b64"]); falls back to REQ-049's synthetic
        # red-dot overlay (ai_target_screenshot) when no live marker ran.
        ev.marker_screenshot = (
            evidence.get("marker_screenshot")
            or evidence.get("ai_target_screenshot")
        )
        ev.before_dom_summary = evidence.get("before_dom")
        ev.after_dom_summary = evidence.get("after_dom")

        # Compute SHA-256 hashes for screenshot integrity
        if ev.before_screenshot:
            ev.screenshot_hashes["before"] = _hash_data_url(ev.before_screenshot)
        if ev.after_screenshot:
            ev.screenshot_hashes["after"] = _hash_data_url(ev.after_screenshot)
        if ev.marker_screenshot:
            ev.screenshot_hashes["marker"] = _hash_data_url(ev.marker_screenshot)

        self.steps.append(ev)
        return ev

    def finalize(self):
        """Mark the record as complete and compute overall status."""
        self.finished_at = time.time()
        if not self.steps:
            self.overall_status = "no_steps"
            return

        statuses = [s.actual_status for s in self.steps]
        if all(s in ("done", "passed", "skipped") for s in statuses):
            # All done/passed, or some skipped (remaining after agent done)
            if any(s in ("done", "passed") for s in statuses):
                self.overall_status = "passed"
            else:
                self.overall_status = "no_steps"
        elif any(s == "error" for s in statuses):
            self.overall_status = "error"
        elif any(s in ("failed", "element_not_found") for s in statuses):
            self.overall_status = "failed"
        else:
            self.overall_status = "mixed"

        logger.info("Evidence record %s finalized: %s (%d steps)",
                    self.run_id, self.overall_status, len(self.steps))

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "title": self.title,
            "source_file": self.source_file,
            "executed_by": self.executed_by,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "overall_status": self.overall_status,
            "total_steps": len(self.steps),
            "steps": [s.to_dict() for s in self.steps],
        }

    def get_screenshots(self) -> list[dict]:
        """Get all screenshots as a list for report embedding."""
        shots = []
        for s in self.steps:
            if s.before_screenshot:
                shots.append({
                    "step": s.step_number,
                    "phase": "before",
                    "data_url": s.before_screenshot,
                    "hash": s.screenshot_hashes.get("before", ""),
                })
            if s.after_screenshot:
                shots.append({
                    "step": s.step_number,
                    "phase": "after",
                    "data_url": s.after_screenshot,
                    "hash": s.screenshot_hashes.get("after", ""),
                })
        return shots


def _hash_data_url(data_url: str) -> str:
    """Compute SHA-256 of the binary data in a data URL."""
    if not data_url or "," not in data_url:
        return ""
    raw = data_url.split(",", 1)[1]
    try:
        binary = base64.b64decode(raw)
        return hashlib.sha256(binary).hexdigest()
    except Exception:
        return ""


# --- Active evidence records ---
active_evidence: dict[str, EvidenceRecord] = {}
