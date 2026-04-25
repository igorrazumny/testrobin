"""TestRobin Agent Orchestrator — AI agent with tools replaces rigid step executor.

The agent sees a screenshot + test case goal, decides what to do next using tools
(click, type, navigate, scroll, wait, done, stuck). No pre-compiled steps — the test
case text IS the goal. The AI adapts to screen state.

REQ-025: Agent-based test execution.
"""

import asyncio
import json
import logging
import os
import re
import time

from backend.orchestrator import (
    ExecutionRun, RunStatus, StepResult, StepStatus,
    active_runs, _wait_for_message,
)

logger = logging.getLogger("testrobin")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
AGENT_MODEL = os.getenv("AGENT_MODEL", "gpt-5.4")
MAX_ITERATIONS = 50

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "click",
            "description": "Click at coordinates on the page. Use for buttons, links, inputs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X coordinate (CSS pixels)"},
                    "y": {"type": "integer", "description": "Y coordinate (CSS pixels)"},
                    "description": {"type": "string", "description": "What you're clicking"},
                },
                "required": ["x", "y", "description"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "Type text into a UI element. Pass x,y to click+type in one atomic action (preferred when target is an input field — avoids needing a separate click). Omit x,y to type at current focus.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to type"},
                    "x": {"type": "integer", "description": "Optional X coord of the input to focus before typing"},
                    "y": {"type": "integer", "description": "Optional Y coord of the input to focus before typing"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "navigate",
            "description": "Navigate the browser to a URL.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full URL"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll",
            "description": "Scroll the page to find elements not currently visible.",
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                },
                "required": ["direction"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait",
            "description": "Wait for the page to update (after submitting, when content is loading).",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "integer", "description": "Seconds to wait (1-10)"},
                },
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "done",
            "description": "Test is complete. Call when all test steps are verified.",
            "parameters": {
                "type": "object",
                "properties": {
                    "result": {"type": "string", "enum": ["pass", "fail"]},
                    "summary": {"type": "string", "description": "What happened"},
                },
                "required": ["result", "summary"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "stuck",
            "description": "Cannot proceed. Call when you've tried and the page won't cooperate.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Why you're stuck"},
                },
                "required": ["reason"],
            },
        },
    },
]

STEP_PROMPT = """You are an intelligent test execution agent. You see a screenshot of a web page. Execute the CURRENT STEP below.

DIRTY ENVIRONMENT: The page may contain content from previous sessions. Ignore it. Only act on what YOU are told to do NOW. EXCEPTION: actions listed in "WHAT YOU TRIED THIS STEP" below are YOUR OWN actions this step — their effects on the page are NOT dirty environment, they are the result of what you just did.

CURRENT STEP:
{step_text}

WHAT YOU TRIED THIS STEP (your own actions — page reflects these):
{step_actions}

WHAT YOU DID IN PREVIOUS STEPS (for context):
{history}

RULES:
- Execute THIS STEP only. You don't know what comes next.
- Type the EXACT text specified. Do NOT substitute.
- To type into an input field, call type_text(x, y, text) ONCE — this clicks at (x,y) to focus then types in one atomic action. Do NOT call click() first; that creates a sequence the system can't reliably verify (focus state is invisible in screenshots).
- If the page is loading, use wait().
- If you can't find an element, try scrolling.
- Actions listed in "WHAT YOU TRIED THIS STEP" HAVE happened. If the page now reflects the requested state, call done(result="pass") — do not retry the same action with slightly different coordinates.
- When done with this step, call done(result="pass", summary="what happened").
- If this step failed or you can't do it, call done(result="fail", summary="what went wrong").
- Call stuck(reason="...") if you tried and can't proceed.

COORDINATES: The screenshot is {width}x{height} CSS pixels. Aim for center of target elements.
"""


_MAX_ARG_VALUE_LEN = 200  # cap per-arg-value length in prompt to bound bloat


def _truncate(value, limit=_MAX_ARG_VALUE_LEN):
    """Truncate a repr'd value to limit chars, appending an ellipsis marker."""
    s = repr(value)
    if len(s) <= limit:
        return s
    return s[:limit] + "…(truncated)"


def _format_step_actions(actions):
    """Format per-step action log for the agent prompt (REQ-032).

    actions: list of (tool_name, tool_args_dict, result_str) tuples.
    Returns a bulleted string, one line per attempted action. Long arg values
    are truncated to keep prompt bloat bounded. Defensive against malformed
    tool_args (non-dict values are coerced to {}).
    """
    if not actions:
        return "Nothing yet — this is your first attempt at this step."
    lines = []
    for tool_name, tool_args, result in actions:
        if not isinstance(tool_args, dict):
            tool_args = {}
        args_str = ", ".join(
            f"{k}={_truncate(v)}" for k, v in tool_args.items() if k != "description"
        )
        lines.append(f"- {tool_name}({args_str}) → {result}")
    return "\n".join(lines)


# REQ-034: merge adjacent "Click [input]" + "Type X" lines so the agent
# executes them via type_text(x, y, text) atomic call (REQ-033) and avoids
# the unverifiable focus state of a standalone click-on-input step.

# Input-family keywords detected with word boundaries. Matches "field" but
# not "fielding"; matches "input" but not "inputs of some kind". Multi-word
# phrases ("text area", "search box") are matched as substrings since each
# has a unique compound shape unlikely to false-positive.
_INPUT_KEYWORD_RE = re.compile(
    r"\b(?:input|field|textarea|text\s*box|text\s*area|"
    r"search\s*(?:box|bar|field)|chat\s*(?:box|input|field))\b",
    re.IGNORECASE,
)

_CLICK_VERB_RE = re.compile(r"\bclick\b", re.IGNORECASE)
_TYPE_VERB_RE = re.compile(r"\b(?:type|enter)\b", re.IGNORECASE)


def _is_click_on_input(line):
    """True if the line is a 'Click on [an input]' instruction.

    Uses word boundaries on both 'click' and the input keywords to avoid
    matching substrings inside larger words ('clicked', 'fielding').
    """
    if not _CLICK_VERB_RE.search(line):
        return False
    return bool(_INPUT_KEYWORD_RE.search(line))


def _is_type_step(line):
    """True if the line is a 'Type ...' or 'Enter ...' instruction.

    Word-boundary on both sides so 'typed' / 'typing' / 'entered' don't match.
    Accepts whatever follows the verb (punctuation, symbols, blank), since
    we don't want to reject pathological-but-valid scripts.
    """
    return bool(_TYPE_VERB_RE.search(line))


def _strip_leading_number(line):
    """Strip a leading 'N. ' or 'N) ' step number from a line."""
    return re.sub(r'^\s*\d+[.)]\s*', '', line).strip()


def _merge_click_and_type(click_line, type_line):
    """Merge 'Click on [target]' + 'Type X' into 'Type X in [target]'."""
    cur = _strip_leading_number(click_line)
    nxt = _strip_leading_number(type_line)
    # cur: "Click on the chat input field with placeholder 'Ask me anything...'"
    # nxt: "Type 'What is the largest planet?'"
    # Strip the click verb to get the target description.
    target = re.sub(r'(?i)^click\s+(on\s+)?', '', cur).strip()
    return f"{nxt} in {target}"


def merge_click_type_pairs(lines):
    """REQ-034: merge adjacent click-on-input + type lines into a single line.

    Single-step injection (REQ-031) feeds the agent one step at a time. A
    standalone "click on input" step has no visually verifiable post-condition
    (focus state, cursor blink, isn't reliably captured), so the agent loops
    with slightly different coordinates until it hits max attempts. Merging
    with the immediately-following type step lets the agent execute via
    type_text(x, y, text) (REQ-033) — atomic click+type whose post-condition
    (typed text appears in input) IS verifiable.

    lines: list of stripped, non-empty script lines.
    Returns: list of lines with merge applied. Pass-through for non-matching pairs.
    """
    merged = []
    i = 0
    while i < len(lines):
        cur = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else None
        if nxt and _is_click_on_input(cur) and _is_type_step(nxt):
            merged.append(_merge_click_and_type(cur, nxt))
            i += 2
        else:
            merged.append(cur)
            i += 1
    return merged


async def agent_execute_run(run: ExecutionRun, ws_send, ws_receive_queue,
                            on_step_complete=None):
    """Single-step injection: orchestrator feeds agent ONE step at a time."""
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY not set — agent cannot run")

    run.status = RunStatus.RUNNING
    run.started_at = time.time()
    run.abort_requested = False
    active_runs[run.run_id] = run

    # Build step list from raw script or compiled steps
    step_texts = []
    if run.script_text:
        raw_lines = [
            line.strip() for line in run.script_text.strip().split("\n")
            if line.strip()
        ]
        # REQ-034: merge adjacent "Click [input]" + "Type X" pairs so the agent
        # executes them via REQ-033's atomic type_text(x, y, text).
        step_texts = merge_click_type_pairs(raw_lines)
        if len(step_texts) != len(raw_lines):
            logger.info(
                "Merged %d click+type pair(s); %d lines -> %d steps",
                len(raw_lines) - len(step_texts), len(raw_lines), len(step_texts),
            )
    if not step_texts and run.steps:
        step_texts = [
            f"{s['step_number']}. {s.get('description', s.get('intent', ''))}"
            for s in run.steps
        ]

    logger.info("Agent run %s started: %d steps, model=%s",
                run.run_id, len(step_texts), AGENT_MODEL)

    completed_history = []  # what was done so far (text summaries)
    last_screenshot_b64 = None
    iteration = 0  # global iteration counter for CDP step numbers

    await ws_send({"type": "start_run", "run_id": run.run_id})

    try:
        # Single-step injection: feed agent ONE step at a time
        for step_idx, step_text in enumerate(step_texts):
            if run.abort_requested:
                _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                run.status = RunStatus.ABORTED
                run.status_message = "Stopped by user"
                break

            run.current_step = step_idx + 1
            run.status_message = f"Step {step_idx + 1}/{len(step_texts)}: {step_text[:50]}"
            logger.info("=== STEP %d/%d: %s ===", step_idx + 1, len(step_texts), step_text[:60])

            # REQ-032: per-step action log — resets at each step start.
            step_actions = []

            # Agent gets max 5 iterations per step (tool calls to complete one step)
            step_done = False
            for attempt in range(5):
                if run.abort_requested:
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = "Stopped by user"
                    step_done = True
                    break

                iteration += 1

                # 1. Take screenshot
                await ws_send({"type": "take_screenshot", "step": iteration})
                ss_data = await _wait_for_message(
                    "screenshot_result", iteration, ws_receive_queue, timeout=15, run=run)

                if ss_data is None:
                    logger.warning("Step %d: screenshot timeout", step_idx + 1)
                    _record_step(run, step_idx, "screenshot_timeout", {},
                                 StepStatus.FAILED, on_step_complete)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = "Screenshot timeout"
                    step_done = True
                    break

                screenshot_b64 = ss_data.get("screenshot", "")
                viewport = ss_data.get("viewport", {})
                width = viewport.get("width", 1024)
                height = viewport.get("height", 768)
                if "," in screenshot_b64:
                    screenshot_b64 = screenshot_b64.split(",", 1)[1]
                last_screenshot_b64 = screenshot_b64

                # 2. Build prompt for THIS step only
                safe_step = step_text.replace("{", "{{").replace("}", "}}")
                history_text = "\n".join(completed_history[-5:]) if completed_history else "Nothing yet — this is the first step."
                step_actions_text = _format_step_actions(step_actions)
                system = STEP_PROMPT.format(
                    step_text=safe_step, history=history_text,
                    step_actions=step_actions_text,
                    width=width, height=height)

                messages = [
                    {"role": "system", "content": system},
                    {"role": "user", "content": [
                        {"type": "text", "text": f"Execute this step now: {safe_step}"},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{screenshot_b64}"}},
                    ]},
                ]

                # 3. Call AI
                try:
                    import requests as req_lib
                    def _call_ai():
                        r = req_lib.post(
                            "https://api.openai.com/v1/chat/completions",
                            headers={"Authorization": f"Bearer {OPENAI_API_KEY}",
                                     "Content-Type": "application/json"},
                            json={"model": AGENT_MODEL, "messages": messages,
                                  "tools": TOOLS, "max_completion_tokens": 500},
                            timeout=60,
                        )
                        if r.status_code != 200:
                            logger.error("OpenAI API error %d: %s", r.status_code, r.text[:500])
                        r.raise_for_status()
                        return r.json()
                    data = await asyncio.to_thread(_call_ai)
                except Exception as exc:
                    logger.error("Step %d AI call failed: %s", step_idx + 1, exc)
                    _record_step(run, step_idx, "ai_error", {"error": str(exc)},
                                 StepStatus.FAILED, on_step_complete, screenshot_b64)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"AI call failed: {exc}"
                    step_done = True
                    break

                # Log consumption
                usage = data.get("usage", {})
                from backend.audit import log_consumption
                log_consumption("agent_step", data.get("model", AGENT_MODEL),
                                usage.get("total_tokens", 0))

                # 4. Parse tool call
                choice = data.get("choices", [{}])[0].get("message", {})
                tool_calls = choice.get("tool_calls", [])
                reasoning = choice.get("content", "")

                if not tool_calls:
                    logger.info("Step %d attempt %d: thinking — %s",
                                step_idx + 1, attempt + 1, (reasoning or "")[:60])
                    continue

                tool = tool_calls[0]
                func = tool.get("function", {})
                tool_name = func.get("name", "unknown")
                raw_args = func.get("arguments", "")
                try:
                    tool_args = json.loads(raw_args) if raw_args else {}
                except (json.JSONDecodeError, TypeError):
                    continue  # bad args, retry

                logger.info("Step %d attempt %d: %s(%s)",
                            step_idx + 1, attempt + 1, tool_name, json.dumps(tool_args)[:60])

                # 5. Handle done/stuck from agent
                if tool_name == "done":
                    result = tool_args.get("result", "pass")
                    summary = tool_args.get("summary", "")
                    if result == "pass":
                        # Step completed successfully
                        _record_step(run, step_idx, step_text[:40], tool_args,
                                     StepStatus.PASSED, on_step_complete, screenshot_b64, reasoning)
                        completed_history.append(f"Step {step_idx + 1}: {step_text} → PASS")
                        step_done = True
                        break
                    else:
                        # Step failed
                        _record_step(run, step_idx, step_text[:40], tool_args,
                                     StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning)
                        _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                        run.status = RunStatus.ABORTED
                        run.status_message = f"Step {step_idx + 1} failed: {summary}"
                        step_done = True
                        break

                if tool_name == "stuck":
                    _record_step(run, step_idx, step_text[:40], tool_args,
                                 StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"Stuck at step {step_idx + 1}: {tool_args.get('reason', '')}"
                    step_done = True
                    break

                # 6. Execute action tool
                try:
                    tool_result = await _execute_tool(
                        tool_name, tool_args, ws_send, ws_receive_queue, run, iteration)
                except Exception as exc:
                    logger.error("Step %d tool %s failed: %s", step_idx + 1, tool_name, exc)
                    tool_result = "failed"

                # REQ-032: record this attempt so the next attempt sees it.
                step_actions.append((tool_name, tool_args, tool_result))

                if tool_result in ("timeout", "failed"):
                    logger.warning("Step %d attempt %d: %s transport error: %s",
                                   step_idx + 1, attempt + 1, tool_name, tool_result)
                    continue

                # Action executed — agent will see result in next screenshot
                # Don't mark step done yet — agent needs to call done(pass)

            else:
                # Max attempts for this step — fail it
                if not step_done:
                    _record_step(run, step_idx, step_text[:40], {},
                                 StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"Step {step_idx + 1} exceeded max attempts"
                    break

            if run.status == RunStatus.ABORTED:
                break

        else:
            # All steps completed successfully
            run.status = RunStatus.COMPLETED
            run.status_message = f"All {len(step_texts)} steps passed"

    finally:
        run.finished_at = time.time()
        await ws_send({"type": "finish_run",
                       "summary": run.status_message or run.status.value})
        logger.info("Agent run %s finished: %s (%d iterations)",
                     run.run_id, run.status.value, len(run.results))


def _pad_remaining_steps(run, terminal_status, on_step_complete=None, last_screenshot_b64=None):
    """Pad run.results so every compiled step has a result for the dashboard and evidence."""
    pad_status = terminal_status if terminal_status == StepStatus.PASSED else StepStatus.SKIPPED
    pad_data_status = "done" if pad_status == StepStatus.PASSED else "skipped"
    while len(run.results) < len(run.steps):
        idx = len(run.results)
        step_dict = run.steps[idx] if idx < len(run.steps) else {"step_number": idx + 1}
        pad = StepResult(step_number=idx + 1)
        pad.status = pad_status
        pad.started_at = time.time()
        pad.finished_at = time.time()
        pad.result_data = {"status": pad_data_status}
        if last_screenshot_b64:
            pad.result_data["evidence"] = {
                "before_screenshot": f"data:image/png;base64,{last_screenshot_b64}",
            }
        run.results.append(pad)
        if on_step_complete:
            on_step_complete(step_dict, pad)


def _record_step(run, iteration, tool_name, tool_args, status,
                 on_step_complete, screenshot_b64=None, reasoning=None):
    """Record a step result with full evidence."""
    step_dict = {
        "step_number": iteration + 1,
        "intent": f"{tool_name}({json.dumps(tool_args)[:60]})",
        "action_type": tool_name,
    }
    step_result = StepResult(step_number=iteration + 1)
    step_result.started_at = time.time()
    step_result.finished_at = time.time()
    step_result.status = status
    step_result.action_sent = step_dict
    step_result.result_data = {
        "tool": tool_name,
        "args": tool_args,
        "status": "done" if status == StepStatus.PASSED else "failed",
    }
    # Store screenshot in evidence format so evidence.py can find it
    if screenshot_b64:
        step_result.result_data["evidence"] = {
            "before_screenshot": f"data:image/png;base64,{screenshot_b64}",
        }
    if reasoning:
        step_result.result_data["reasoning"] = reasoning
    run.results.append(step_result)
    if on_step_complete:
        on_step_complete(step_dict, step_result)


async def _execute_tool(name, args, ws_send, ws_receive_queue, run, iteration):
    """Execute a tool via the extension's CDP layer."""

    if name == "click":
        x, y = args.get("x", 0), args.get("y", 0)
        await ws_send({"type": "click_at", "step": iteration, "x": x, "y": y})
        result = await _wait_for_message(
            "action_result", iteration, ws_receive_queue, timeout=10, run=run)
        await asyncio.sleep(0.5)
        status = result.get("data", {}).get("status", "unknown") if result else "timeout"
        return status

    if name == "type_text":
        text = args.get("text", "")
        # REQ-033: x,y are optional — when provided, extension clicks then types
        # in one atomic action; when omitted (or 0), types at current focus.
        x = args.get("x", 0) or 0
        y = args.get("y", 0) or 0
        await ws_send({"type": "type_at", "step": iteration,
                       "x": x, "y": y, "value": text})
        result = await _wait_for_message(
            "action_result", iteration, ws_receive_queue, timeout=10, run=run)
        return result.get("data", {}).get("status", "unknown") if result else "timeout"

    if name == "navigate":
        url = args.get("url", "")
        await ws_send({"type": "execute_action", "step": iteration,
                       "action": {"action_type": "navigate", "target": url}})
        result = await _wait_for_message(
            "action_result", iteration, ws_receive_queue, timeout=30, run=run)
        await asyncio.sleep(2)
        return result.get("data", {}).get("status", "unknown") if result else "timeout"

    if name == "scroll":
        direction = args.get("direction", "down")
        await ws_send({"type": "scroll_viewport", "step": iteration,
                       "direction": direction})
        result = await _wait_for_message(
            "scroll_result", iteration, ws_receive_queue, timeout=5, run=run)
        return "scrolled" if result else "timeout"

    if name == "wait":
        seconds = min(args.get("seconds", 3), 10)
        await asyncio.sleep(seconds)
        return f"waited {seconds}s"

    if name in ("done", "stuck"):
        return name

    return f"unknown tool: {name}"
