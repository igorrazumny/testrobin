"""TestRobin Evidence Recorder — captures step-level execution evidence."""

import asyncio
import base64
import hashlib
import logging
import os
import time

logger = logging.getLogger("testrobin")

# REQ-582: the narrative provider-call timeout MUST stay < the outer attach wait_for
# timeout, so the worker thread always dies (on its own call_chat timeout) before wait_for stops
# awaiting it — no orphaned thread can later mutate the record. Keep these linked if either changes.
_NARRATIVE_CALL_TIMEOUT_S = 15.0
_NARRATIVE_ATTACH_TIMEOUT_S = 30.0
# REQ-573 (amended 2026-11-08) clause 6: a run's report is served once its record is complete, which
# includes REQ-582's narrative, attached after the run within this wait or given up; a narrative that
# arrives after the wait is discarded, so a served report never changes.
NARRATIVE_WAIT_S = 60.0


def _overview_enabled():
    return os.getenv("TESTROBIN_GENERATE_OVERVIEW", "true").lower() not in ("false", "0", "no")
assert _NARRATIVE_CALL_TIMEOUT_S < _NARRATIVE_ATTACH_TIMEOUT_S, \
    "REQ-582: the provider-call timeout must be < the attach wait_for timeout (the worker thread " \
    "must die on its own timeout before wait_for stops awaiting it, so it can't mutate the record)"

# REQ-582: markers of a model REFUSAL / non-answer. Such a reply must NOT land in a Pharma
# audit report — we keep the deterministic fallback instead. Lowercased substring match. Kept
# refusal-SPECIFIC (e.g. "i cannot help", not bare "i cannot") so a legitimate failure narrative
# — "the agent could not find the button", "the test cannot be considered passed" — is NOT rejected.
_REFUSAL_MARKERS = (
    "i'm sorry", "i am sorry", "as an ai", "as a language model",
    "i cannot help", "i can't help", "i cannot assist", "i can't assist",
    "cannot assist with", "unable to assist", "unable to help",
    "i cannot fulfill", "i cannot comply", "i cannot provide a",
)


def _looks_like_refusal(text: str) -> bool:
    """REQ-582: True if the model returned a refusal / non-answer that should not be rendered in an
    audit report (the deterministic fallback is used instead)."""
    low = text.lower()
    return any(m in low for m in _REFUSAL_MARKERS)


def _redact_action(action):
    """REQ-573 (amended 2026-11-07) clause 7: typed text never enters the record. A password typed into a
    field would otherwise reach the readable report and the evidence JSON.
    The action keeps its tool, coordinates, result and time, and the text's length."""
    a = dict(action or {})
    args = dict(a.get("args") or {}) if isinstance(a.get("args"), dict) else {}
    if a.get("tool") == "type_text" and "text" in args:
        text = args.pop("text")
        args["text_chars"] = len(text) if isinstance(text, str) else 0
    a["args"] = args
    return a


class StepEvidence:
    """Evidence for a single executed step."""

    __slots__ = ("step_number", "intent", "user_text", "action_type", "target", "value",
                 "expected_result", "actual_status", "error",
                 "before_screenshot", "after_screenshot", "marker_screenshot",
                 "before_dom_summary", "after_dom_summary",
                 "started_at", "finished_at",
                 "screenshot_hashes", "hitl_intervention", "step_summary",
                 # REQ-573 (amended 2026-11-07): what the pictures are and how the step was judged
                 "before_at", "after_at", "actions", "capture_semantics", "missing", "not_run",
                 "verification_method", "tool_args", "actions_done", "criterion_source")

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
        # REQ-582: the agent's own per-step observation from done(summary="what happened").
        # Audit-grade input for the run-level execution-summary narrative.
        self.step_summary = ""
        # REQ-573 (amended 2026-11-07). capture_semantics 2: before_screenshot is the page before
        # the step's first action and after_screenshot the page the result was assessed on, each
        # with its capture time; actions is the step's page-action count (0: a checking step);
        # missing says why a picture is absent; not_run marks a padded step. None (older records):
        # the single picture under before_screenshot is in fact the state after the step.
        self.before_at = None
        self.after_at = None
        self.actions = None
        self.capture_semantics = None
        self.missing = None
        self.not_run = False
        self.verification_method = ""   # REQ-036's closed set, as the engine recorded it
        self.tool_args = None           # the arguments of the call that closed the step (done/stuck)
        self.actions_done = None        # the page actions the step made, in order (tool, args, result, at); None: not recorded
        self.criterion_source = ""      # "inferred" when the expected result is the compiler's reading, "user" when the user wrote it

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
            "step_summary": self.step_summary,
            "before_at": self.before_at,
            "after_at": self.after_at,
            "actions": self.actions,
            "capture_semantics": self.capture_semantics,
            "missing": self.missing,
            "not_run": self.not_run,
            "verification_method": self.verification_method,
            "tool_args": self.tool_args,
            "actions_done": self.actions_done,
            "criterion_source": self.criterion_source,
        }


class EvidenceRecord:
    """Full evidence record for a test execution run."""

    def __init__(self, run_id: str, title: str, source_file: str, initiated_by: str = "",
                 mode: str = "", config_id: str = "", testrobin_version: str = "", script_text: str = "",
                 app_name: str = "", app_url: str = ""):
        self.run_id = run_id
        self.title = title
        self.source_file = source_file
        self.created_at = time.time()
        self.finished_at = None
        # REQ-573 (amended 2026-11-07), clause 1: who initiated the run and what executed it. A value
        # the caller did not record stays "" and the report prints "Not recorded".
        self.initiated_by = initiated_by
        self.mode = mode                      # "headless" (TestRobin's browser) or "extension" (the user's)
        self.browser = ""                     # set once the browser is up, e.g. "Chromium 141.0, 1280x1024"
        self.config_id = config_id            # backend.execution_config.config_id() of this process
        self.testrobin_version = testrobin_version
        self.script_text = script_text        # the script as run; its digest is the test case's revision
        self.app_name = app_name
        self.app_url = app_url
        self.executed_by = (f"TestRobin automation, version {testrobin_version or 'dev'}"
                            + (f", configuration {config_id}" if config_id else ""))
        self.steps: list[StepEvidence] = []
        self.overall_status = "pending"
        # REQ-582: a verbal overview of the WHOLE test set for the PDF Execution Summary.
        # Set to a deterministic fallback at finalize(); the rich model-written narrative is
        # generated in a background thread by the caller and overwrites it (best-effort).
        self.execution_summary = ""
        # REQ-573 clause 6: "pending" between finalize and the narrative's arrival or the end of the wait;
        # "settled" once the report may be served and will not change.
        self.narrative_state = "settled"
        self.narrative_deadline = None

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
        # REQ-582: the agent's own per-step observation, routed via result_data (done summary).
        ev.step_summary = result_data.get("step_summary", "")
        ev.started_at = result_data.get("started_at", time.time())
        ev.finished_at = result_data.get("finished_at", time.time())

        status = result_data.get("status", "unknown")
        ev.actual_status = status
        ev.error = result_data.get("error")
        ev.verification_method = result_data.get("verification_method") or ""
        ev.tool_args = result_data.get("args")

        # Extract evidence from extension response
        evidence = result_data.get("evidence", {}) or {}
        ev.before_screenshot = evidence.get("before_screenshot")
        ev.after_screenshot = evidence.get("after_screenshot")
        # REQ-573 (amended 2026-11-07): the pictures' times and meaning, when the engine recorded them
        ev.before_at = evidence.get("before_at")
        ev.after_at = evidence.get("after_at")
        ev.actions = evidence.get("actions")
        ev.capture_semantics = evidence.get("capture_semantics")
        ev.missing = evidence.get("missing")
        ev.not_run = bool(evidence.get("not_run"))
        ev.criterion_source = step.get("criterion_source", "") or ""
        acts = evidence.get("actions_done")  # None for an older record: the report says "Not recorded"
        ev.actions_done = ([_redact_action(a) for a in acts] if acts is not None
                           else ([] if evidence.get("capture_semantics") == 2 else None))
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

    def finalize(self, narrative_pending: bool = False):
        """Mark the record as complete and compute overall status.

        narrative_pending: the caller will attach REQ-582's narrative next (the run path does; the batch
        path does not), so the report waits for it, bounded by NARRATIVE_WAIT_S (REQ-573 clause 6)."""
        self.finished_at = time.time()
        self.narrative_state = "pending" if narrative_pending and _overview_enabled() else "settled"
        self.narrative_deadline = self.finished_at + NARRATIVE_WAIT_S if self.narrative_state == "pending" else None
        if not self.steps:
            self.overall_status = "no_steps"
        else:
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

        # REQ-582: always set a deterministic execution-summary fallback so the report is never
        # blank. The rich model-written narrative is generated separately (in a thread, by the
        # caller via generate_execution_summary_narrative) and overwrites this best-effort.
        self.execution_summary = self._fallback_summary()

    def _status_counts(self):
        """REQ-582: status buckets IDENTICAL to report._summary_table (so the overview/fallback
        counts match the counts table). Returns (total, passed, failed, errors, skipped)."""
        total = len(self.steps)
        passed = sum(1 for s in self.steps if s.actual_status in ("done", "passed"))
        failed = sum(1 for s in self.steps if s.actual_status in ("failed", "element_not_found"))
        errors = sum(1 for s in self.steps if s.actual_status == "error")
        skipped = sum(1 for s in self.steps if s.actual_status == "skipped")
        return total, passed, failed, errors, skipped

    def _fallback_summary(self) -> str:
        """REQ-582: deterministic one-line overview used when the model narrative is disabled
        or unavailable. Never empty."""
        total, passed, failed, errors, skipped = self._status_counts()
        return (f"Executed {total} step{'s' if total != 1 else ''}: {passed} passed, "
                f"{failed} failed, {errors} errored, {skipped} skipped. "
                f"Overall status: {self.overall_status}.")

    def generate_execution_summary_narrative(self) -> str:
        """REQ-582: a ~2-4 sentence model-written overview of the WHOLE test set, grounded in the
        actual steps + outcomes. BEST-EFFORT — returns the deterministic fallback if generation
        is disabled (env TESTROBIN_GENERATE_OVERVIEW=false) or fails. SYNCHRONOUS (a blocking
        provider call) — the caller MUST invoke it from a thread (asyncio.to_thread) so it never
        blocks the event loop."""
        fallback = self._fallback_summary()
        if os.getenv("TESTROBIN_GENERATE_OVERVIEW", "true").lower() in ("false", "0", "no"):
            return fallback
        if not self.steps:
            return fallback
        total, passed, failed, errors, skipped = self._status_counts()
        # Token budget: prioritize the most informative steps — failures first, then the last
        # few (the outcome), then the rest; cap at 12; render in step order for readability.
        def _score(idx_step):
            i, s = idx_step
            sc = 1
            if s.actual_status in ("failed", "element_not_found", "error"):
                sc += 10
            if i >= len(self.steps) - 3:
                sc += 2
            return sc
        ranked = sorted(enumerate(self.steps), key=_score, reverse=True)[:12]
        chosen = sorted((s for _, s in ranked), key=lambda s: s.step_number)

        # Prompt-budget guard: cap each step's text injected into the NARRATIVE PROMPT so a
        # pathological multi-paragraph agent summary (x12 steps) can't blow the model's context
        # window — which would silently degrade this feature to the fallback. The FULL text is
        # untouched in StepEvidence and still shown in the per-step appendix; this bound is for
        # the summary prompt only (forced by the API context window, not a data truncation).
        def _cap(text: str, n: int) -> str:
            text = (text or "").strip()
            return text if len(text) <= n else text[:n].rstrip() + "…"

        lines = []
        for s in chosen:
            line = f"- Step {s.step_number}: {_cap(s.user_text or s.intent, 200)} -> {s.actual_status}"
            if s.step_summary:
                line += f" (note: {_cap(s.step_summary, 300)})"
            lines.append(line)
        step_list = "\n".join(lines)
        system = (
            "You are a regulatory-compliant test-execution analyst writing for a Pharma auditor. "
            "Given a test case title, its executed steps (instruction + outcome status + the "
            "agent's own per-step observation), and the overall result, write a 2-4 sentence "
            "plain-English narrative covering: (1) what the test set covered (scope/goal), "
            "(2) how it executed (what went right, what failed), and (3) the overall outcome. "
            "Be factual and concise. Ground every statement entirely in the provided data — never "
            "invent steps or outcomes. If execution was mixed or failed, the narrative MUST state "
            "the failure clearly and MUST NOT claim success. Output ONLY the narrative text — no "
            "markdown, no headings, no preamble, no bullet points."
        )
        user = (
            f"Test Case: {self.title}\n\n"
            f"Steps executed ({total} total — {passed} passed, {failed} failed, {errors} errors, "
            f"{skipped} skipped):\n{step_list}\n\n"
            f"Overall result: {self.overall_status}\n\n"
            "Write a 2-4 sentence execution summary."
        )
        try:
            from backend.inference_provider import call_chat
            resp = call_chat("agent",
                             [{"role": "system", "content": system},
                              {"role": "user", "content": user}],
                             max_completion_tokens=200, timeout=_NARRATIVE_CALL_TIMEOUT_S)
            resp.raise_for_status()
            text = (resp.json()["choices"][0]["message"]["content"] or "").strip()
            # Quality gate: a too-short or refusal-style reply is junk for an audit report —
            # keep the deterministic fallback rather than render it.
            if len(text) < 25 or _looks_like_refusal(text):
                logger.warning("REQ-582 narrative rejected (too short / refusal), using fallback: %r",
                               text[:80])
                return fallback
            return text
        except Exception as exc:
            # exc_info=True: the provider/response shape can drift (KeyError etc.) — keep the
            # traceback so a 100%-fallback regression is debuggable, not silent.
            logger.warning("REQ-582 overview generation failed, using fallback: %s", exc, exc_info=True)
            return fallback

    async def attach_narrative_async(self, timeout: float = _NARRATIVE_ATTACH_TIMEOUT_S) -> None:
        """REQ-582: generate the model narrative in a worker thread and store it on
        execution_summary — best-effort. NEVER raises and NEVER blocks the event loop longer than
        `timeout`: the synchronous provider call runs via asyncio.to_thread under asyncio.wait_for,
        and any failure/timeout leaves the deterministic fallback finalize() already set. The
        caller (run finalize) can therefore ALWAYS proceed to persist the trace afterwards.

        Note: wait_for cancels the AWAIT on timeout; the worker thread may run on to its own
        call_chat timeout (15.0s) and is then discarded — it never mutates the record. Extracted
        from main.py so this guard is unit-testable (backend.main isn't importable in the minimal
        test env; this method is)."""
        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(self.generate_execution_summary_narrative),
                timeout=timeout)
            if self.report_ready():  # REQ-573 clause 6: the report was served meanwhile; it does not change
                logger.warning("REQ-573: the narrative for %s arrived after the wait; discarded", self.run_id)
            else:
                self.execution_summary = text
        except Exception as exc:  # noqa: BLE001 — narrative is best-effort, must never break finalize
            logger.warning("REQ-582 narrative attach failed, keeping fallback: %s", exc, exc_info=True)
        finally:
            self.narrative_state = "settled"

    def report_ready(self) -> bool:
        """REQ-573 clause 6: the report may be served once the record is complete: finalized, and the
        narrative attached or given up. Once this returns True it stays True, and the record no longer changes."""
        if self.finished_at is None:
            return False
        if self.narrative_state == "pending" and self.narrative_deadline is not None and time.time() > self.narrative_deadline:
            self.narrative_state = "settled"  # given up: the deterministic summary stands
        return self.narrative_state == "settled"

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "title": self.title,
            "source_file": self.source_file,
            "executed_by": self.executed_by,
            "initiated_by": self.initiated_by,
            "mode": self.mode,
            "browser": self.browser,
            "config_id": self.config_id,
            "testrobin_version": self.testrobin_version,
            "script_sha256": hashlib.sha256((self.script_text or "").encode("utf-8")).hexdigest() if self.script_text else "",
            "app_name": self.app_name,
            "app_url": self.app_url,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "overall_status": self.overall_status,
            "execution_summary": self.execution_summary,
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
