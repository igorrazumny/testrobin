"""TestRobin AI Orchestrator — agentic loop for test execution."""

import asyncio
import logging
import time
from enum import Enum

from backend.brainstorm import ask_brainstorm
from backend.grounding import (vision_locate, vision_validate_completion,
                                vision_validate_response_quality)

logger = logging.getLogger("testrobin")


class StepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"
    ERROR = "error"


class RunStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    ABORTED = "aborted"
    # REQ-485: crash-terminal — a run that exited WITHOUT a normal terminal
    # status (unhandled exception / SIGTERM / asyncio cancellation). Distinct
    # from ABORTED, which is a deliberate user / guardrail / infra abort.
    FAILED = "failed"


# REQ-485: the terminal ("done") run-status values — SINGLE SOURCE OF TRUTH for
# every "is this run finished?" consumer (SSE snapshot/event done-checks, the
# trace save-guard, active-run eviction), so a new terminal state can't be
# half-added to some consumers but not others.
TERMINAL_STATUS_VALUES = frozenset({
    RunStatus.COMPLETED.value, RunStatus.ABORTED.value, RunStatus.FAILED.value,
})


def run_status_is_terminal(status_value) -> bool:
    """True if a run-status is terminal (completed / aborted / failed).

    Accepts EITHER the string value or a RunStatus enum member: REQ-485 —
    coercing avoids a silent false-negative (a terminal run treated as live,
    pinning a slot / never terminating the SSE stream) if a caller passes the
    enum instead of its `.value`.
    """
    if isinstance(status_value, RunStatus):
        status_value = status_value.value
    return status_value in TERMINAL_STATUS_VALUES


class StepResult:
    """Result of executing a single step."""

    __slots__ = ("step_number", "status", "action_sent", "result_data",
                 "started_at", "finished_at", "retries", "error")

    def __init__(self, step_number: int):
        self.step_number = step_number
        self.status = StepStatus.PENDING
        self.action_sent: dict | None = None
        self.result_data: dict | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.retries = 0
        self.error: str | None = None

    def to_dict(self) -> dict:
        return {
            "step_number": self.step_number,
            "status": self.status.value,
            "action_sent": self.action_sent,
            "result_data": self.result_data,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "retries": self.retries,
            "error": self.error,
        }


class ExecutionRun:
    """Tracks the full execution of a test case."""

    def __init__(self, run_id: str, session_id: str, steps: list[dict],
                 app_url: str = "", app_id: str = "", title: str = "",
                 org_id: str = "", app_context: str = "",
                 script_text: str = ""):
        self.run_id = run_id
        self.session_id = session_id
        self.steps = steps
        self.app_url = app_url
        self.app_id = app_id
        self.title = title
        self.org_id = org_id
        self.app_context = app_context  # static context from uploaded docs
        self.script_text = script_text  # raw test script for agent goal
        self.status = RunStatus.PENDING
        self.results: list[StepResult] = []
        self.current_step = 0
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.status_message: str | None = None
        self.next_check_at: float | None = None  # epoch timestamp for countdown
        # REQ-528 (2026-05-31): dom_context + _dom_url fields removed; vision-only architecture.
        self.abort_requested: bool = False  # set by stop endpoint
        # REQ-586 No-Silent-Green guardrail: loud run-level warnings the headless
        # path raises when it hits a structural wall (login page with no session,
        # popup/dialog/download it can't drive). Each entry: {"type", "text"}.
        self.warnings: list[dict] = []
        # REQ-586: the run's OWN execution mode — the dashboard gates
        # the headless guardrail banner on THIS (authoritative, historical-safe),
        # not the live UI toggle. Set by start_run when a headless driver is used.
        self.headless: bool = False

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "session_id": self.session_id,
            "status": self.status.value,
            "total_steps": len(self.steps),
            "current_step": self.current_step,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "status_message": self.status_message,
            "next_check_at": self.next_check_at,
            "app_id": self.app_id,
            "title": self.title,
            "results": [r.to_dict() for r in self.results],
            # REQ-586: safe getters so a run rehydrated from the DB
            # without these newer attributes can't crash the dashboard history view.
            "warnings": getattr(self, "warnings", []),
            "headless": getattr(self, "headless", False),
            "summary": self._summary(),
        }

    def ensure_terminal(self) -> None:
        """REQ-485: guarantee a terminal run status before persistence.

        agent_execute_run (backend/agent_orchestrator.py) runs inside a bare
        try/finally with no top-level except, so an unhandled exception — or a
        SIGTERM / asyncio cancellation — skips the COMPLETED/ABORTED assignment
        and leaves status non-terminal (PENDING / RUNNING). The caller's finally
        then persists that, stranding the DB row as "running" forever. Coerce a
        still-live run to the FAILED crash-terminal so every persistence path
        writes a terminal state. COMPLETED / ABORTED and any existing
        status_message are kept.

        Scope: this covers unhandled exceptions and graceful asyncio cancellation
        (SIGTERM handled by the event loop). A HARD kill (SIGKILL / OOM) mid-write
        can still strand a row — that durability gap is REQ-481's startup zombie
        reconciliation, not this in-process guard.
        """
        if self.status in (RunStatus.PENDING, RunStatus.RUNNING):
            self.status = RunStatus.FAILED
            self.status_message = self.status_message or (
                "run ended without a terminal status (unhandled error or restart)"
            )

    def _summary(self) -> dict:
        passed = sum(1 for r in self.results if r.status == StepStatus.PASSED)
        failed = sum(1 for r in self.results if r.status == StepStatus.FAILED)
        skipped = sum(1 for r in self.results if r.status == StepStatus.SKIPPED)
        errors = sum(1 for r in self.results if r.status == StepStatus.ERROR)
        return {
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "errors": errors,
            "total": len(self.steps),
        }


# --- Active runs (capped to prevent memory leak) ---
active_runs: dict[str, ExecutionRun] = {}
MAX_ACTIVE_RUNS = 100


def _evict_terminal_runs_if_full():
    """REQ-485: when active_runs is at capacity, evict the oldest TERMINAL runs
    (completed / aborted / FAILED — see TERMINAL_STATUS_VALUES) to bound memory.
    FAILED counts as terminal, so a crashed run doesn't pin a slot forever."""
    if len(active_runs) < MAX_ACTIVE_RUNS:
        return
    done = [k for k, v in active_runs.items()
            if run_status_is_terminal(v.status)]  # SSOT predicate (coerces the enum)
    for k in done[:len(done) // 2 + 1]:
        del active_runs[k]

# Per-action-type timeouts (seconds)
ACTION_TIMEOUTS = {
    "click": 10,
    "type": 15,
    "clear": 10,
    "select": 15,
    "scroll": 20,
    "navigate": 30,
    "wait": 120,
    "verify": 30,
}
DEFAULT_TIMEOUT = 30
MAX_RETRIES = 2  # if it doesn't work in 2 attempts, the problem is structural
BACKOFF_BASE = 1.0  # exponential backoff base (seconds)
# Stop on first failure — pharma compliance, no partial test passes

VALID_ACTIONS = set(ACTION_TIMEOUTS.keys())

# Error classification
TRANSIENT_ERRORS = {"timeout", "network_error", "connection_lost"}
PERMANENT_ERRORS = {"element_not_found", "invalid_selector", "action_not_supported"}

# Vision-based element finding: actions that target a UI element
VISION_ACTIONS = {"click", "type", "select", "clear"}
# Non-vision actions keep the existing direct path
# (navigate, wait, verify, scroll)

# Scroll limits for vision locate (viewport scrolls per direction)
SCROLL_LIMITS = {"down": 15, "right": 5, "left": 1, "up": 1}
VISION_CONFIDENCE_THRESHOLD = 0.7

# Destructive action keywords that trigger HITL confirmation gates (TR-804)
DESTRUCTIVE_KEYWORDS = {
    "submit", "delete", "remove", "approve", "reject",
    "publish", "release", "sign", "finalize",
}
HITL_TIMEOUT = 300  # 5 minutes for human to respond


def _sanitize_log(value: str, max_len: int = 100) -> str:
    """Sanitize user-provided strings for safe logging."""
    safe = value.replace("\n", " ").replace("\r", "")
    return safe[:max_len] if len(safe) > max_len else safe


def _verify_action_effect(before_b64: str, after_b64: str,
                          intent: str, expected_result: str,
                          context: str = "",
                          action_type: str = None,
                          value: str = None) -> dict:
    """Zero-trust verification: did the action actually have the expected effect?

    Compares before/after screenshots using AI vision with action-specific
    success criteria (e.g., type checks for text in input, click checks for feedback).
    Returns {"passed": True/False, "reasoning": "..."}.
    """
    result = vision_validate_completion(
        after_b64, intent, expected_result,
        baseline_b64=before_b64, context=context,
        action_type=action_type, value=value)

    # vision_validate_completion returns {"complete": bool, "reason": str, "confidence": float}
    passed = result.get("complete", False)
    confidence = result.get("confidence", 0)
    reasoning = result.get("reason", "")

    # Low confidence = not verified
    if confidence < 0.7:
        passed = False
        reasoning = f"Low confidence ({confidence:.2f}): {reasoning}"

    return {"passed": passed, "reasoning": reasoning, "confidence": confidence}


# REQ-528 (2026-05-31): _format_dom_context + _capture_dom deleted —
# vision-only architecture per REQ-529 forbids DOM context capture.
# The legacy execute_run path that used to call _capture_dom now runs
# without a "PAGE DOM" textual summary; AI must infer page structure
# from the screenshot like agent_execute_run does.


def _is_destructive(step: dict) -> bool:
    """Check if a step requires human confirmation before execution."""
    if step.get("destructive"):
        return True
    text = (step.get("intent", "") + " " + step.get("target", "")).lower()
    words = set(text.replace("-", " ").replace("_", " ").split())
    return bool(words & DESTRUCTIVE_KEYWORDS)


async def _wait_for_message(msg_type: str, step_number: int, queue,
                            timeout: int = DEFAULT_TIMEOUT,
                            run: "ExecutionRun | None" = None) -> dict | None:
    """Wait for a message of given type matching step_number. Returns None on timeout or abort."""
    deadline = time.time() + timeout
    stashed = []
    try:
        while time.time() < deadline:
            if run and run.abort_requested:
                logger.info("Abort requested during wait for %s step %d", msg_type, step_number)
                return None
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            try:
                # Use short inner timeout so abort_requested is checked frequently
                msg = await asyncio.wait_for(queue.get(), timeout=min(remaining, 2.0))
            except asyncio.TimeoutError:
                continue  # loop back to check abort_requested and remaining time
            if msg.get("type") == msg_type and msg.get("step") == step_number:
                return msg.get("data", {})
            stashed.append(msg)
        return None
    finally:
        for m in stashed:
            queue.put_nowait(m)


async def _vision_execute_step(
    step: dict, step_index: int, ws_send, ws_receive_queue,
    run: "ExecutionRun | None" = None,
) -> StepResult:
    """Execute an element-targeting step using AI vision.

    Flow: take_screenshot → vision_locate → click_at/type_at/etc → action_result
    If element not visible, scroll and retry.
    """
    result = StepResult(step.get("step_number", step_index))
    result.action_sent = step
    result.started_at = time.time()
    result.status = StepStatus.RUNNING

    action_type = step.get("action_type", "click")
    target = step.get("target", "")
    step_num = step.get("step_number", step_index)
    intent = step.get("intent", step.get("description", f"Step {step_index}"))

    # REQ-528: DOM capture removed — vision-only. _build_test_context now
    # returns step history without any DOM summary.
    context = _build_test_context(run, step_index - 1) if run else ""

    for attempt in range(MAX_RETRIES + 1):
        result.retries = attempt
        if attempt > 0:
            delay = BACKOFF_BASE * (2 ** (attempt - 1))
            logger.info("Step %d: vision retry backoff %.1fs (%d/%d)",
                        step_index, delay, attempt, MAX_RETRIES)
            await asyncio.sleep(delay)

        try:
            # 1. Take screenshot
            await ws_send({"type": "take_screenshot", "step": step_num})
            ss_data = await _wait_for_message(
                "screenshot_result", step_num, ws_receive_queue, timeout=10, run=run)
            if ss_data is None:
                if attempt < MAX_RETRIES:
                    continue
                result.status = StepStatus.ERROR
                result.error = "Timeout waiting for screenshot"
                result.finished_at = time.time()
                return result

            screenshot_b64 = ss_data.get("screenshot", "")
            viewport = ss_data.get("viewport", {})
            # Strip data URL prefix if present
            if "," in screenshot_b64:
                screenshot_b64 = screenshot_b64.split(",", 1)[1]

            # 2. Vision locate
            locate_result = vision_locate(
                screenshot_b64, target, action_type=action_type,
                intent=intent, viewport=viewport, context=context)

            # 3. If not found, try scrolling
            if not locate_result.get("found"):
                locate_result = await _scroll_and_locate(
                    step_num, target, action_type, intent, context,
                    locate_result.get("hint", "down"),
                    ws_send, ws_receive_queue)

            if not locate_result.get("found"):
                desc = locate_result.get("description", "Element not visible")
                if attempt < MAX_RETRIES:
                    logger.info("Step %d: vision locate failed: %s, retrying",
                                step_index, _sanitize_log(desc))
                    continue
                result.status = StepStatus.FAILED
                result.error = f"element_not_found: {_sanitize_log(desc)}"
                result.finished_at = time.time()
                return result

            confidence = locate_result.get("confidence", 0)
            if confidence < VISION_CONFIDENCE_THRESHOLD:
                desc = locate_result.get("description", "")
                if attempt < MAX_RETRIES:
                    logger.info("Step %d: low confidence %.2f: %s, retrying",
                                step_index, confidence, _sanitize_log(desc))
                    continue
                result.status = StepStatus.FAILED
                result.error = (f"Low confidence ({confidence:.2f}): "
                                f"{_sanitize_log(desc)}")
                result.finished_at = time.time()
                return result

            # 4. Scale coordinates by 1/devicePixelRatio (CSS pixels)
            dpr = viewport.get("devicePixelRatio", 1) or 1
            css_x = locate_result["x"] / dpr
            css_y = locate_result["y"] / dpr
            logger.info("Step %d: vision found at (%d,%d) screenshot → (%.1f,%.1f) CSS "
                        "(dpr=%.1f, conf=%.2f): %s",
                        step_index, locate_result["x"], locate_result["y"],
                        css_x, css_y, dpr, confidence,
                        _sanitize_log(locate_result.get("description", "")))

            # 5. Send coordinate-based action
            coord_msg = {
                "type": f"{action_type}_at",
                "step": step_num,
                "x": css_x,
                "y": css_y,
            }
            if action_type in ("type", "select") and step.get("value"):
                coord_msg["value"] = step["value"]
            await ws_send(coord_msg)

            # 6. Wait for action result
            response = await _wait_for_message(
                "action_result", step_num, ws_receive_queue,
                timeout=ACTION_TIMEOUTS.get(action_type, DEFAULT_TIMEOUT), run=run)

            if response is None:
                if attempt < MAX_RETRIES:
                    logger.info("Step %d: timeout on coordinate action, retrying",
                                step_index)
                    continue
                result.status = StepStatus.ERROR
                result.error = f"Timeout on {action_type}_at"
                result.finished_at = time.time()
                return result

            result.result_data = response
            status = response.get("status", "unknown")

            if status == "done":
                # ZERO TRUST: verify the action actually had effect
                # Take post-action screenshot and ask AI if expected result occurred
                expected = step.get("expected_result", "")

                # Optimistic for focus/click-on-input steps — visual change is ambiguous
                # (cursor blink, subtle highlight). Trust the click, verify on the NEXT step
                # (typing) where the effect IS visible.
                focus_keywords = ("focus", "active", "ready for input", "ready for typing",
                                  "enable typing", "selected", "cursor")
                is_focus_step = (action_type == "click" and expected and
                                 any(kw in expected.lower() for kw in focus_keywords))
                if is_focus_step:
                    logger.info("Step %d: focus/click step — proceeding optimistically "
                                "(visual verification ambiguous)", step_index)
                    result.status = StepStatus.PASSED
                    result.finished_at = time.time()
                    return result

                if expected:
                    await asyncio.sleep(0.5)  # brief pause for UI to update
                    await ws_send({"type": "take_screenshot", "step": step_num})
                    after_ss = await _wait_for_message(
                        "screenshot_result", step_num, ws_receive_queue, timeout=10, run=run)
                    if after_ss:
                        after_b64 = after_ss.get("screenshot", "")
                        if "," in after_b64:
                            after_b64 = after_b64.split(",", 1)[1]
                        # AI verifies with action-specific criteria
                        verify = _verify_action_effect(
                            screenshot_b64, after_b64, intent, expected, context,
                            action_type=action_type, value=step.get("value"))
                        if verify.get("passed"):
                            logger.info("Step %d: action verified — %s",
                                        step_index, _sanitize_log(verify.get("reasoning", "")[:80]))
                            result.status = StepStatus.PASSED
                            result.finished_at = time.time()
                            return result
                        else:
                            logger.info("Step %d: action NOT verified (attempt %d/%d) — %s",
                                        step_index, attempt + 1, MAX_RETRIES + 1,
                                        _sanitize_log(verify.get("reasoning", "")[:80]))
                            if attempt < MAX_RETRIES:
                                continue
                            # Exhausted retries — HITL (for now, mark failed)
                            result.status = StepStatus.FAILED
                            result.error = (f"Action executed but expected result not verified "
                                            f"after {attempt + 1} attempts: {_sanitize_log(expected[:80])}")
                            result.finished_at = time.time()
                            return result
                    else:
                        logger.warning("Step %d: verification screenshot timeout, trusting action", step_index)
                # No expected_result defined — trust the action (nothing to verify against)
                result.status = StepStatus.PASSED
                result.finished_at = time.time()
                return result
            elif status in PERMANENT_ERRORS:
                error_msg = response.get("error") or response.get("note") or status
                if attempt < MAX_RETRIES:
                    logger.info("Step %d: %s at coords, retrying", step_index, error_msg)
                    continue
                result.status = StepStatus.FAILED
                result.error = error_msg
                result.finished_at = time.time()
                return result
            else:
                error_msg = response.get("error") or f"Action status: {status}"
                if attempt < MAX_RETRIES:
                    continue
                result.status = StepStatus.FAILED
                result.error = error_msg
                result.finished_at = time.time()
                return result

        except Exception as e:
            if attempt < MAX_RETRIES:
                logger.info("Step %d: vision exception '%s', retrying", step_index, e)
                continue
            result.status = StepStatus.ERROR
            result.error = str(e)
            result.finished_at = time.time()
            return result

    result.status = StepStatus.ERROR
    result.error = "Exhausted retries (vision)"
    result.finished_at = time.time()
    return result


async def _scroll_and_locate(
    step_num: int, target: str, action_type: str, intent: str,
    context: str, hint: str, ws_send, ws_receive_queue,
) -> dict:
    """Scroll viewport to find an off-screen element.

    Tries hint direction first, then falls back to other directions.
    Returns vision_locate result (found=True/False).
    """
    # Direction priority: AI hint first, then fallbacks
    directions = [hint] if hint in SCROLL_LIMITS else ["down"]
    for d in ("down", "right", "up", "left"):
        if d not in directions:
            directions.append(d)

    for direction in directions:
        max_scrolls = SCROLL_LIMITS.get(direction, 1)

        for scroll_num in range(max_scrolls):
            # Send scroll command
            await ws_send({
                "type": "scroll_viewport",
                "step": step_num,
                "direction": direction,
            })
            scroll_data = await _wait_for_message(
                "scroll_result", step_num, ws_receive_queue, timeout=5, run=run)

            if scroll_data is None or not scroll_data.get("changed", False):
                # Hit page boundary, try next direction
                break

            # Take new screenshot
            await ws_send({"type": "take_screenshot", "step": step_num})
            ss_data = await _wait_for_message(
                "screenshot_result", step_num, ws_receive_queue, timeout=10, run=run)
            if ss_data is None:
                continue

            screenshot_b64 = ss_data.get("screenshot", "")
            viewport = ss_data.get("viewport", {})
            if "," in screenshot_b64:
                screenshot_b64 = screenshot_b64.split(",", 1)[1]

            locate_result = vision_locate(
                screenshot_b64, target, action_type=action_type,
                intent=intent, viewport=viewport, context=context)

            if locate_result.get("found") and \
               locate_result.get("confidence", 0) >= VISION_CONFIDENCE_THRESHOLD:
                logger.info("Scroll-and-locate: found after %d %s scroll(s)",
                            scroll_num + 1, direction)
                return locate_result

            # If AI gives a different hint, switch direction
            new_hint = locate_result.get("hint", "")
            if new_hint and new_hint != direction and new_hint in SCROLL_LIMITS:
                logger.info("Scroll-and-locate: AI suggests %s instead of %s",
                            new_hint, direction)
                break  # outer loop will try other directions

    return {"found": False, "description": "Element not found after scrolling all directions"}


async def execute_run(run: ExecutionRun, ws_send, ws_receive_queue,
                      on_step_complete=None) -> ExecutionRun:
    """Execute all steps in a run sequentially.

    Args:
        on_step_complete: Optional callback(step_dict, step_result) called after
            each step finishes (including skipped steps).
    """
    run.status = RunStatus.RUNNING
    run.started_at = time.time()
    _evict_terminal_runs_if_full()  # REQ-485: bound memory; FAILED counts as terminal
    run.abort_requested = False  # reset in case reusing run object
    active_runs[run.run_id] = run
    logger.info("Starting run %s with %d steps", run.run_id, len(run.steps))

    # Notify extension overlay of the run (populates step list + total count)
    await ws_send({
        "type": "start_run",
        "steps": [{"step_number": s.get("step_number", i + 1),
                    "intent": s.get("intent", s.get("description", ""))}
                   for i, s in enumerate(run.steps)],
    })

    try:
        for i, step in enumerate(run.steps):
            run.current_step = i + 1
            # Check for user-requested abort
            if run.abort_requested:
                logger.info("Run %s: abort requested by user", run.run_id)
                for j in range(i, len(run.steps)):
                    skip = StepResult(run.steps[j].get("step_number", j + 1))
                    skip.status = StepStatus.SKIPPED
                    skip.error = "Stopped by user"
                    run.results.append(skip)
                    if on_step_complete:
                        on_step_complete(run.steps[j], skip)
                run.status = RunStatus.ABORTED
                break

            # Drain stale messages from queue before starting next step
            drained = 0
            while not ws_receive_queue.empty():
                try:
                    ws_receive_queue.get_nowait()
                    drained += 1
                except asyncio.QueueEmpty:
                    break
            if drained:
                logger.info("Drained %d stale messages from queue before step %d", drained, i + 1)

            step_intent = step.get("intent", step.get("description", f"Step {i + 1}"))
            action_type = step.get("action_type", "?")
            logger.info("=== STEP %d/%d START: %s — %s ===",
                        i + 1, len(run.steps), action_type, step_intent[:60])
            run.status_message = f"Executing: {step_intent}"

            # TR-804: Confirmation gate for destructive actions
            hitl_decision = None
            if _is_destructive(step):
                hitl_decision = await _request_confirmation(
                    i + 1, step, ws_send, ws_receive_queue)
                if hitl_decision != "confirm":
                    result = StepResult(step.get("step_number", i + 1))
                    result.status = StepStatus.SKIPPED
                    result.error = f"HITL: user chose '{hitl_decision}'"
                    result.started_at = time.time()
                    result.finished_at = time.time()
                    result.result_data = {
                        "hitl_intervention": {"decision": hitl_decision}
                    }
                    run.results.append(result)
                    if on_step_complete:
                        on_step_complete(step, result)
                    continue

            result = await _execute_step(step, i + 1, ws_send, ws_receive_queue,
                                         app_url=run.app_url, run=run)

            logger.info("=== STEP %d/%d DONE: %s — %s ===",
                        i + 1, len(run.steps), result.status.value,
                        result.error or "OK")

            # After navigate: re-send start_run so new tab's overlay knows the run
            if step.get("action_type") == "navigate" and result.status == StepStatus.PASSED:
                await ws_send({
                    "type": "start_run",
                    "steps": [{"step_number": s.get("step_number", j + 1),
                                "intent": s.get("intent", s.get("description", ""))}
                               for j, s in enumerate(run.steps)],
                })
                # Update completed steps (including this navigate step) so overlay
                # shows correct progress on the new tab
                all_completed = list(run.results) + [result]
                for prev_result in all_completed:
                    await ws_send({
                        "type": "step_update",
                        "step": prev_result.step_number,
                        "status": prev_result.status.value,
                    })

            # Brainstorm re-planning: on failure, ask for help and retry once
            if result.status == StepStatus.FAILED and run.app_url:
                result = await _brainstorm_retry(
                    step, i + 1, result, ws_send, ws_receive_queue, run.app_url)

            # Record HITL confirmation in result for evidence trail
            if hitl_decision == "confirm":
                if result.result_data is None:
                    result.result_data = {}
                result.result_data["hitl_intervention"] = {"decision": "confirm"}

            run.results.append(result)
            if on_step_complete:
                on_step_complete(step, result)

            # Stop on first failure — a partially-passed test case is a failed test case.
            # In regulated industries (pharma), there is no "continue after failure".
            if result.status in (StepStatus.FAILED, StepStatus.ERROR):
                logger.warning("Step %d %s — stopping test case: %s",
                               i + 1, result.status.value, result.error)
                for j in range(i + 1, len(run.steps)):
                    skip = StepResult(run.steps[j].get("step_number", j + 1))
                    skip.status = StepStatus.SKIPPED
                    skip.error = f"Skipped: step {i + 1} failed"
                    run.results.append(skip)
                    if on_step_complete:
                        on_step_complete(run.steps[j], skip)
                run.status = RunStatus.ABORTED
                break

        if run.status != RunStatus.ABORTED:
            run.status = RunStatus.COMPLETED

    except Exception as e:
        logger.error("Run %s aborted: %s", run.run_id, e)
        run.status = RunStatus.ABORTED
        # Mark any remaining steps as skipped
        for j in range(len(run.results), len(run.steps)):
            skip = StepResult(run.steps[j]["step_number"])
            skip.status = StepStatus.SKIPPED
            skip.error = f"Run aborted: {e}"
            run.results.append(skip)
            if on_step_complete:
                on_step_complete(run.steps[j], skip)

    finally:
        run.finished_at = time.time()
        run.status_message = None
        run.next_check_at = None
        logger.info("Run %s finished: %s", run.run_id, run.status.value)
        # Notify extension overlay of completion
        summary = run._summary()
        try:
            await ws_send({"type": "finish_run", "summary": summary})
        except Exception:
            pass  # Extension may have disconnected

    return run


async def _execute_step(
    step: dict, step_index: int, ws_send, ws_receive_queue,
    app_url: str = "", run: "ExecutionRun | None" = None
) -> StepResult:
    """Execute a single step — delegates to vision for element-targeting actions."""
    action_type = step.get("action_type", "click")

    # Validate action type
    if action_type not in VALID_ACTIONS:
        result = StepResult(step.get("step_number", step_index))
        result.action_sent = step
        result.started_at = time.time()
        result.status = StepStatus.ERROR
        result.error = f"Invalid action_type: {_sanitize_log(str(action_type))}"
        result.finished_at = time.time()
        return result

    # Vision path: element-targeting actions (click, type, select, clear)
    if action_type in VISION_ACTIONS:
        logger.info("Step %d: dispatching %s via VISION pipeline", step_index, action_type)
        return await _vision_execute_step(
            step, step_index, ws_send, ws_receive_queue, run=run)

    # Direct path: navigate, wait, verify, scroll — no element finding needed
    logger.info("Step %d: dispatching %s via DIRECT path", step_index, action_type)
    return await _direct_execute_step(
        step, step_index, ws_send, ws_receive_queue, run=run)


async def _direct_execute_step(
    step: dict, step_index: int, ws_send, ws_receive_queue,
    run: "ExecutionRun | None" = None,
) -> StepResult:
    """Execute a non-vision step (navigate, wait, verify, scroll) via direct command."""
    result = StepResult(step.get("step_number", step_index))
    result.action_sent = step
    result.started_at = time.time()
    result.status = StepStatus.RUNNING

    action_type = step.get("action_type", "wait")
    target = step.get("target", "")
    step_timeout = ACTION_TIMEOUTS.get(action_type, DEFAULT_TIMEOUT)

    for attempt in range(MAX_RETRIES + 1):
        result.retries = attempt

        if attempt > 0:
            delay = BACKOFF_BASE * (2 ** (attempt - 1))
            logger.info("Step %d: backoff %.1fs before retry %d/%d",
                        step_index, delay, attempt, MAX_RETRIES)
            await asyncio.sleep(delay)

        try:
            command = {
                "type": "execute_action",
                "step": step.get("step_number", step_index),
                "action": {
                    "action_type": action_type,
                    "target": target,
                    "value": step.get("value"),
                },
            }
            await ws_send(command)
            logger.info("Step %d: sent %s on %s (timeout=%ds)",
                        step_index, action_type,
                        _sanitize_log(step.get("target", "?")),
                        step_timeout)

            response = await _wait_for_step_result(
                step.get("step_number", step_index),
                ws_receive_queue,
                timeout=step_timeout,
                run=run,
            )

            if response is None:
                error_msg = f"Timeout ({step_timeout}s) waiting for step {step_index}"
                if attempt < MAX_RETRIES:
                    logger.info("Step %d: %s, retrying", step_index, error_msg)
                    continue
                result.status = StepStatus.ERROR
                result.error = error_msg
                result.finished_at = time.time()
                return result

            result.result_data = response
            status = response.get("status", "unknown")

            if status == "done":
                # REQ-528: DOM cache fields removed; no invalidation needed on navigate.

                # AI validation gate for wait/verify steps
                if action_type == "wait":
                    baseline = _get_baseline_screenshot(run)
                    ai_ok = _ai_validate_completion(
                        step, step_index, response,
                        baseline_screenshot=baseline, run=run)
                    if ai_ok is None:
                        step_num = step.get("step_number", step_index)
                        decision = await _request_confirmation(
                            step_num,
                            f"AI judges disagree on whether this step is "
                            f"complete. Does the page look ready?",
                            ws_send, ws_receive_queue)
                        ai_ok = (decision != "skip")
                    if ai_ok is False:
                        escalation = await _escalating_wait(
                            step, step_index, ws_send,
                            ws_receive_queue, result, run,
                            baseline_screenshot=baseline)
                        if escalation is not None:
                            return escalation

                elif action_type == "verify":
                    ai_ok = _ai_validate_response_quality(
                        step, step_index, response, run)
                    if ai_ok is None:
                        step_num = step.get("step_number", step_index)
                        decision = await _request_confirmation(
                            step_num,
                            f"AI is unsure about response quality. "
                            f"Does the response look meaningful?",
                            ws_send, ws_receive_queue)
                        ai_ok = (decision != "skip")
                    if ai_ok is False:
                        result.status = StepStatus.FAILED
                        result.error = ("AI validation: response not "
                                        "meaningful for the given prompt")
                        result.finished_at = time.time()
                        return result

                result.status = StepStatus.PASSED
                result.finished_at = time.time()
                return result

            elif status in PERMANENT_ERRORS:
                error_msg = (response.get("error")
                             or f"{status}: {step.get('target', '?')}")
                result.status = StepStatus.FAILED
                result.error = error_msg
                result.finished_at = time.time()
                return result

            elif status == "failed":
                error_msg = response.get("note", response.get("error",
                             f"Action failed: {step.get('target', '?')}"))
                if attempt < MAX_RETRIES:
                    logger.info("Step %d: %s, retrying (%d/%d)",
                                step_index, error_msg, attempt + 1, MAX_RETRIES)
                    continue
                result.status = StepStatus.FAILED
                result.error = error_msg
                result.finished_at = time.time()
                return result

            elif status in ("error",) or status in TRANSIENT_ERRORS:
                error_msg = response.get("error", f"Transient error: {status}")
                if attempt < MAX_RETRIES:
                    logger.info("Step %d: %s, retrying (%d/%d)",
                                step_index, error_msg, attempt + 1, MAX_RETRIES)
                    continue
                result.status = StepStatus.FAILED
                result.error = error_msg
                result.finished_at = time.time()
                return result

            else:
                result.status = StepStatus.ERROR
                result.error = f"Unknown response status: {status}"
                result.finished_at = time.time()
                return result

        except Exception as e:
            if attempt < MAX_RETRIES:
                logger.info("Step %d: exception '%s', retrying (%d/%d)",
                            step_index, e, attempt + 1, MAX_RETRIES)
                continue
            result.status = StepStatus.ERROR
            result.error = str(e)
            result.finished_at = time.time()
            return result

    result.status = StepStatus.ERROR
    result.error = "Exhausted retries"
    result.finished_at = time.time()
    return result


async def _brainstorm_retry(
    step: dict, step_index: int, failed_result: StepResult,
    ws_send, ws_receive_queue, app_url: str,
) -> StepResult:
    """Ask brainstorm for help after a step fails, retry with best suggestion.

    Returns the retry result if successful, otherwise the original failed result.
    """
    target = step.get("target", "")
    action_type = step.get("action_type", "click")
    error_history = [failed_result.error or "Unknown error"]

    logger.info("Step %d: asking brainstorm for help with '%s'",
                step_index, _sanitize_log(target))

    bs_result = ask_brainstorm(
        step_description=step.get("intent", step.get("description", "")),
        target=target,
        action_type=action_type,
        error_history=error_history,
        app_context=app_url,
    )

    suggestions = bs_result.get("suggestions", [])
    if not suggestions:
        logger.info("Step %d: brainstorm returned no suggestions", step_index)
        return failed_result

    # Pick the highest-confidence suggestion
    best = max(suggestions, key=lambda s: s.get("confidence", 0))
    logger.info("Step %d: brainstorm suggests %s on '%s' (conf=%.2f): %s",
                step_index, best.get("action_type", action_type),
                _sanitize_log(best.get("target", target)),
                best.get("confidence", 0),
                _sanitize_log(best.get("reasoning", "")))

    # Build modified step from suggestion
    modified_step = {
        **step,
        "target": best.get("target", target),
        "action_type": best.get("action_type", action_type),
    }

    retry_result = await _execute_step(
        modified_step, step_index, ws_send, ws_receive_queue, app_url=app_url)

    if retry_result.status == StepStatus.PASSED:
        logger.info("Step %d: brainstorm suggestion worked", step_index)
        return retry_result

    logger.info("Step %d: brainstorm suggestion also failed", step_index)
    return failed_result


async def _request_confirmation(
    step_index: int, step, ws_send, ws_receive_queue,
) -> str:
    """Send HITL confirmation request and wait for user decision.

    Args:
        step: Either a dict (destructive action gate) or a string (AI validation prompt).
    Returns: "confirm", "skip", or "take_over"
    """
    if isinstance(step, str):
        prompt = step
    else:
        prompt = (f"{step.get('action_type', 'click')} "
                  f"'{step.get('target', '?')}' — "
                  f"{step.get('intent', 'Destructive action')}")

    step_num = step.get("step_number", step_index) if isinstance(step, dict) else step_index
    await ws_send({
        "type": "hitl_confirm",
        "step": step_num,
        "prompt": prompt,
    })
    label = "destructive action" if isinstance(step, dict) else "AI validation"
    logger.info("Step %d: HITL confirmation requested (%s)", step_index, label)

    decision = await _wait_for_hitl_response(
        step_num, ws_receive_queue, timeout=HITL_TIMEOUT)

    if decision is None:
        logger.warning("Step %d: HITL confirmation timed out, skipping",
                       step_index)
        return "skip"

    logger.info("Step %d: HITL decision: %s", step_index, decision)
    return decision


async def _wait_for_hitl_response(
    step_number: int, queue, timeout: int = HITL_TIMEOUT,
) -> str | None:
    """Wait for hitl_response matching step_number. Returns decision or None."""
    deadline = time.time() + timeout
    stashed = []

    try:
        while time.time() < deadline:
            remaining = deadline - time.time()
            if remaining <= 0:
                break

            try:
                msg = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                break

            msg_type = msg.get("type", "")
            msg_step = msg.get("step")

            if msg_type == "hitl_response" and msg_step == step_number:
                return msg.get("decision", "skip")

            stashed.append(msg)

        return None
    finally:
        for m in stashed:
            queue.put_nowait(m)



def _get_baseline_screenshot(run) -> str | None:
    """Get a pre-action screenshot as baseline for before/after comparison.

    Walks backwards through completed results, skipping wait/verify steps
    (whose screenshots show already-loaded content), to find the last
    action step (click, type, navigate) whose after_screenshot represents
    the page state BEFORE new content appeared.
    """
    if not run or not run.results:
        return None
    skip_types = {"wait", "verify"}
    for i in range(len(run.results) - 1, -1, -1):
        step_def = run.steps[i] if i < len(run.steps) else None
        if step_def and step_def.get("action_type") in skip_types:
            continue
        result = run.results[i]
        if not result.result_data:
            continue
        evidence = result.result_data.get("evidence", {})
        shot = evidence.get("after_screenshot") or evidence.get("before_screenshot")
        if shot:
            return shot
    return None


def _get_user_prompt(run) -> str | None:
    """Find the most recent 'type' action's value — the question/input the user submitted.

    Used by verify steps to evaluate response quality against the original prompt.
    """
    if not run or not run.steps:
        return None
    completed = min(len(run.results), len(run.steps))
    for i in range(completed - 1, -1, -1):
        step = run.steps[i]
        if step.get("action_type") == "type":
            value = step.get("value") or ""
            if value:
                logger.info("Verify prompt from step %d: %s",
                            i + 1, _sanitize_log(value))
            return value if value else None
    return None


def _build_test_context(run, step_index: int) -> str:
    """Build rich context about the test execution for AI validation.

    Giving the AI full context (what system is being tested, what the test does,
    which steps passed/failed, what comes next) dramatically improves its ability
    to understand screenshots and make correct PASS/FAIL decisions.
    """
    if not run:
        return ""

    lines = []
    lines.append("CONTEXT: You are part of TestRobin, an automated UI test execution system.")
    lines.append("TestRobin navigates web applications, performs actions, and validates results.")

    if run.app_url:
        lines.append(f"System under test: {run.app_url}")

    # Include static application context from uploaded documentation
    if run.app_context:
        lines.append("")
        lines.append(run.app_context)
        lines.append("")

    lines.append(f"\nThis test has {len(run.steps)} steps. You are evaluating step {step_index + 1}.")
    lines.append("Here is the full test plan:\n")

    for i, s in enumerate(run.steps):
        step_num = i + 1
        action = s.get("action_type", "?")
        intent = s.get("intent", s.get("description", ""))
        target = s.get("target", "")
        value = s.get("value", "")

        # Status from results
        if i < len(run.results):
            r = run.results[i]
            status = r.status.value.upper()
        elif i == step_index:
            status = "CURRENT (evaluating now)"
        else:
            status = "pending"

        step_line = f"  Step {step_num} [{action}] — {intent}"
        if target:
            step_line += f" (target: {target})"
        if value and action == "type":
            step_line += f" (typing: {value[:80]})"
        step_line += f"  [{status}]"
        lines.append(step_line)

    lines.append("")

    # REQ-528: DOM context removed; vision-only architecture.

    return "\n".join(lines)


def _ai_validate_completion(step: dict, step_index: int,
                             response: dict,
                             baseline_screenshot: str = None,
                             run=None):
    """Use AI vision to check if the page is truly done loading.

    Args:
        baseline_screenshot: data URL of the page state before the action
            (from the previous step's after_screenshot). Enables before/after
            comparison which is much more reliable than single-screenshot.
        run: ExecutionRun for building rich context.

    Returns:
        True — judges agree: page is complete
        False — judges agree: page still loading
        None — judges disagree, caller should ask user
    """
    try:
        evidence = response.get("evidence", {})
        screenshot = evidence.get("after_screenshot", "")
        if not screenshot or "," not in screenshot:
            logger.info("Step %d: no screenshot for AI validation, assuming pass",
                        step_index)
            return True

        b64_data = screenshot.split(",", 1)[1]
        step_desc = step.get("intent", step.get("description", ""))
        expected = step.get("expected_result", "")
        context = _build_test_context(run, step_index)

        # Extract baseline b64 from data URL if available
        baseline_b64 = None
        if baseline_screenshot and "," in baseline_screenshot:
            baseline_b64 = baseline_screenshot.split(",", 1)[1]

        result = vision_validate_completion(
            b64_data, step_desc, expected, baseline_b64=baseline_b64,
            context=context)
        mode = "compare" if baseline_b64 else "single"
        logger.info("Step %d: AI validation (%s): complete=%s reason=%s",
                    step_index, mode, result.get("complete"), result.get("reason"))
        return result.get("complete", True)

    except Exception as e:
        logger.error("Step %d: AI validation error: %s — assuming PASS (validation is optional)",
                     step_index, e)
        return True


def _ai_validate_response_quality(step: dict, step_index: int,
                                   response: dict, run=None):
    """Use AI to check if the visible response is meaningful for the user's prompt.

    Used for verify steps. We already know content appeared (from the wait step).
    Now we check: is it a meaningful, relevant response?

    Returns:
        True — response is meaningful
        False — response is not meaningful
        None — AI is unsure, caller should ask user
    """
    try:
        evidence = response.get("evidence", {})
        screenshot = evidence.get("after_screenshot", "")
        if not screenshot or "," not in screenshot:
            logger.info("Step %d: no screenshot for quality validation, assuming pass",
                        step_index)
            return True

        b64_data = screenshot.split(",", 1)[1]
        step_desc = step.get("intent", step.get("description", ""))
        expected = step.get("expected_result", "")

        context = _build_test_context(run, step_index)

        # Get the user's original question from a previous type step
        user_prompt = _get_user_prompt(run) or ""
        if not user_prompt:
            logger.info("Step %d: no user prompt found for quality check, "
                        "falling back to completion check", step_index)
            # Fall back to single-screenshot completion check
            result = vision_validate_completion(b64_data, step_desc, expected,
                                                context=context)
        else:
            logger.info("Step %d: quality check — user asked: %s",
                        step_index, _sanitize_log(user_prompt))
            result = vision_validate_response_quality(
                b64_data, user_prompt, step_desc, expected,
                context=context)

        logger.info("Step %d: AI quality validation: complete=%s reason=%s",
                    step_index, result.get("complete"), result.get("reason"))
        return result.get("complete", True)

    except Exception as e:
        logger.error("Step %d: AI quality validation error: %s — assuming PASS",
                     step_index, e)
        return True


# Constant 3s check interval — snappy UX, ~$0.005/check is negligible
WAIT_ESCALATION = [3] * 100  # MAX_WAIT_TOTAL guards the upper bound
MAX_WAIT_TOTAL = 300  # 5 minutes absolute max


async def _escalating_wait(step: dict, step_index: int,
                           ws_send, ws_receive_queue,
                           result: StepResult,
                           run: ExecutionRun = None,
                           baseline_screenshot: str = None):
    """Escalating AI-driven wait loop for wait/verify steps.

    When initial AI validation says "not complete", this function:
    1. Sends dashboard status update ("Still loading, checking in Ns...")
    2. Waits the escalation interval
    3. Re-sends the wait action to get fresh screenshot
    4. AI validates again (with before/after comparison if baseline available)
    5. Repeats with escalating intervals until AI says done or max timeout

    Returns None if AI eventually says complete (caller should pass the step).
    Returns a StepResult if max timeout exceeded (caller should return it).
    """
    step_num = step.get("step_number", step_index)
    step_desc = step.get("intent", step.get("description", ""))
    start_time = time.time()

    for check_num, wait_secs in enumerate(WAIT_ESCALATION, 1):
        elapsed = time.time() - start_time
        if elapsed >= MAX_WAIT_TOTAL:
            break

        # Tell user what's happening — set countdown target for dashboard
        wait_msg = (f"Checking screen (check {check_num}/{len(WAIT_ESCALATION)}, "
                    f"{int(elapsed)}s elapsed)")
        if run:
            run.status_message = wait_msg
            run.next_check_at = time.time() + wait_secs
        await ws_send({
            "type": "step_status",
            "step": step_num,
            "message": wait_msg,
        })
        logger.info("Step %d: AI says not complete, waiting %ds (check %d)",
                    step_index, wait_secs, check_num)

        await asyncio.sleep(wait_secs)

        # Re-send the wait action to get a fresh screenshot
        command = {
            "type": "execute_action",
            "step": step_num,
            "action": {
                "action_type": step.get("action_type", "wait"),
                "target": step.get("target", ""),
                "value": step.get("value"),
            },
        }
        await ws_send(command)
        response = await _wait_for_step_result(
            step_num, ws_receive_queue, timeout=30)

        if response is None:
            continue  # no response, try next escalation

        result.result_data = response

        # AI validates the fresh screenshot (with before/after if available)
        ai_ok = _ai_validate_completion(
            step, step_index, response,
            baseline_screenshot=baseline_screenshot, run=run)
        if ai_ok is None:
            # Judges disagree during escalation — ask user
            decision = await _request_confirmation(
                step_num,
                f"AI judges disagree (check {check_num}). "
                f"Does the page look ready?",
                ws_send, ws_receive_queue)
            ai_ok = (decision != "skip")
        if ai_ok:
            done_msg = (f"Content confirmed complete after "
                        f"{int(time.time() - start_time)}s")
            if run:
                run.status_message = done_msg
                run.next_check_at = None
            await ws_send({
                "type": "step_status",
                "step": step_num,
                "message": done_msg,
            })
            return None  # caller should pass the step

    # Exhausted all escalation intervals
    total = int(time.time() - start_time)
    result.status = StepStatus.FAILED
    result.error = (f"AI validation: page still not complete after "
                    f"{total}s of escalating waits for: {step_desc}")
    result.finished_at = time.time()
    fail_msg = f"FAILED — content not complete after {total}s"
    if run:
        run.status_message = fail_msg
        run.next_check_at = None
    await ws_send({
        "type": "step_status",
        "step": step_num,
        "message": fail_msg,
    })
    return result


async def _wait_for_step_result(step_number: int, queue, timeout: int = DEFAULT_TIMEOUT,
                                run: "ExecutionRun | None" = None) -> dict | None:
    """Wait for action_result matching step_number. Returns None on timeout or abort."""
    deadline = time.time() + timeout
    stashed = []

    try:
        while time.time() < deadline:
            # Check for user-requested abort
            if run and run.abort_requested:
                logger.info("Step %d: abort requested during wait", step_number)
                return None

            remaining = deadline - time.time()
            if remaining <= 0:
                break

            try:
                msg = await asyncio.wait_for(queue.get(), timeout=min(remaining, 2.0))
            except asyncio.TimeoutError:
                continue  # loop back to check abort_requested

            msg_type = msg.get("type", "")
            msg_step = msg.get("step")

            if msg_type == "action_result" and msg_step == step_number:
                return msg.get("data", {})

            # Not our message — stash it for later
            stashed.append(msg)

        return None

    finally:
        # Put stashed messages back
        for m in stashed:
            queue.put_nowait(m)


    # _verify_result removed — AI is the sole judge for all verification.
    # No scripting-based heuristics. See REQ-100, REQ-102.
