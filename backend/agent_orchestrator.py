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
            "description": "Type text using keyboard. Click the target input first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to type"},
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

SYSTEM_PROMPT = """You are an intelligent test execution agent. Your goal is to EXECUTE each test step and OBSERVE its effect — not to achieve the end result.

You are testing that the system RESPONDS correctly to your actions. You are NOT checking whether the answer already exists on the page.

DIRTY ENVIRONMENT: The page may contain content from previous test sessions (old questions, old answers, old chat history). This content is IRRELEVANT. Ignore it completely. You must perform YOUR OWN actions and verify YOUR OWN results.

TEST STEPS TO EXECUTE:
{goal}

EXECUTION RULES:
1. Execute steps IN ORDER, one by one. Never skip ahead.
2. Type the EXACT text specified. Do NOT substitute with different content.
3. For TYPE steps: Click the input field first to focus it. If the field already has text, click it, then type the new text (the browser will handle focus). Type the EXACT specified text.
4. For SUBMIT/CLICK steps: Always perform the action. Never assume a previous submit is sufficient.
5. For VERIFY steps: Only verify content that appeared AFTER your own submit action in THIS test run. Old content from previous sessions does not count. Look at the LATEST response only.
6. For WAIT steps: If the page is still loading or the AI is still generating, use wait(). Wait for the response to fully appear before proceeding.
7. If you can't find an element on screen, try scrolling to find it.
8. If a step's observed effect does NOT match what was expected — call done(result="fail", summary="describe what went wrong") immediately.
9. Call done(result="pass", summary="all steps verified") ONLY after you have executed and verified ALL steps.
10. Call stuck(reason="...") if you cannot proceed after trying.

COORDINATES: The screenshot is {width}x{height} CSS pixels. Click coordinates must be within this range. Aim for the center of target elements.
"""


async def agent_execute_run(run: ExecutionRun, ws_send, ws_receive_queue,
                            on_step_complete=None):
    """Main agent loop — observe, reason, act, repeat."""
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY not set — agent cannot run")

    run.status = RunStatus.RUNNING
    run.started_at = time.time()
    run.abort_requested = False
    active_runs[run.run_id] = run

    history = []
    # Use raw script text (user's exact words) as the goal
    if run.script_text:
        goal_text = run.script_text
    elif run.steps:
        goal_text = "\n".join(
            f"{s['step_number']}. {s.get('description', s.get('intent', ''))}"
            for s in run.steps
        )
    else:
        goal_text = run.title

    logger.info("Agent run %s started: goal=%s, model=%s",
                run.run_id, goal_text[:80], AGENT_MODEL)

    last_screenshot_b64 = None  # track last captured screenshot for padding

    await ws_send({"type": "start_run", "run_id": run.run_id})

    try:
        for iteration in range(MAX_ITERATIONS):
            if run.abort_requested:
                run.status = RunStatus.ABORTED
                run.status_message = "Stopped by user"
                break

            # 1. Take screenshot
            await ws_send({"type": "take_screenshot", "step": iteration})
            ss_data = await _wait_for_message(
                "screenshot_result", iteration, ws_receive_queue, timeout=15, run=run)

            if ss_data is None:
                logger.warning("Agent iteration %d: screenshot timeout", iteration)
                _record_step(run, iteration, "screenshot_timeout", {},
                             StepStatus.FAILED, on_step_complete)
                _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                run.status = RunStatus.ABORTED
                run.status_message = "Screenshot timeout — extension not responding"
                break

            screenshot_b64 = ss_data.get("screenshot", "")
            viewport = ss_data.get("viewport", {})
            width = viewport.get("width", 1024)
            height = viewport.get("height", 768)

            if "," in screenshot_b64:
                screenshot_b64 = screenshot_b64.split(",", 1)[1]
            last_screenshot_b64 = screenshot_b64

            # 2. Call AI with screenshot + goal + history + tools (async)
            # Escape braces in user text to prevent str.format() crashes
            safe_goal = goal_text.replace("{", "{{").replace("}", "}}")
            system = SYSTEM_PROMPT.format(goal=safe_goal, width=width, height=height)
            history_text = ""
            if history:
                recent = history[-10:]
                history_text = "ACTIONS SO FAR:\n" + "\n".join(
                    f"- {h['action']}({json.dumps(h.get('args', {}))})"
                    + (f" → {h.get('result', '')}" if h.get('result') else "")
                    for h in recent
                )

            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": [
                    {"type": "text", "text": history_text or "Look at the screenshot and decide what to do first."},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{screenshot_b64}"}},
                ]},
            ]

            try:
                import requests as req_lib
                def _call_ai():
                    payload = {
                        "model": AGENT_MODEL,
                        "messages": messages,
                        "tools": TOOLS,
                        "max_completion_tokens": 500,
                    }
                    r = req_lib.post(
                        "https://api.openai.com/v1/chat/completions",
                        headers={"Authorization": f"Bearer {OPENAI_API_KEY}",
                                 "Content-Type": "application/json"},
                        json=payload,
                        timeout=60,
                    )
                    if r.status_code != 200:
                        logger.error("OpenAI API error %d: %s", r.status_code, r.text[:500])
                    r.raise_for_status()
                    return r.json()
                data = await asyncio.to_thread(_call_ai)
            except Exception as exc:
                logger.error("Agent AI call failed: %s", exc)
                _record_step(run, iteration, "ai_error", {"error": str(exc)},
                             StepStatus.FAILED, on_step_complete, screenshot_b64)
                _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                run.status = RunStatus.ABORTED
                run.status_message = f"AI call failed: {exc}"
                break

            # Log consumption
            usage = data.get("usage", {})
            from backend.audit import log_consumption
            log_consumption("agent_step", data.get("model", AGENT_MODEL),
                            usage.get("total_tokens", 0))

            # 3. Parse tool call
            choice = data.get("choices", [{}])[0].get("message", {})
            tool_calls = choice.get("tool_calls", [])
            reasoning = choice.get("content", "")

            if not tool_calls:
                logger.info("Agent iteration %d: no tool call, thinking: %s",
                            iteration, (reasoning or "")[:100])
                _record_step(run, iteration, "thinking", {"text": (reasoning or "")[:200]},
                             StepStatus.PASSED, on_step_complete, screenshot_b64, reasoning)
                history.append({"action": "thinking", "text": reasoning})
                continue

            tool = tool_calls[0]
            func = tool.get("function", {})
            tool_name = func.get("name", "unknown")
            raw_args = func.get("arguments", "")
            try:
                tool_args = json.loads(raw_args) if raw_args else {}
            except (json.JSONDecodeError, TypeError):
                logger.warning("Agent iteration %d: invalid tool args: %s",
                               iteration, str(raw_args)[:100])
                _record_step(run, iteration, tool_name, {"raw_args": str(raw_args)[:100]},
                             StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning)
                _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                run.status = RunStatus.ABORTED
                run.status_message = f"AI returned invalid tool arguments"
                break

            logger.info("Agent iteration %d: %s(%s)",
                        iteration, tool_name, json.dumps(tool_args)[:80])

            # 4. Execute tool (catch any unexpected errors)
            try:
                tool_result = await _execute_tool(
                    tool_name, tool_args, ws_send, ws_receive_queue, run, iteration)
            except Exception as exc:
                logger.error("Agent tool %s failed: %s", tool_name, exc)
                tool_result = "failed"

            history.append({"action": tool_name, "args": tool_args,
                            "result": tool_result})

            # Update run status for dashboard
            run.current_step = iteration + 1
            run.status_message = f"{tool_name}: {json.dumps(tool_args)[:60]}"

            # 5. Handle terminal tools
            if tool_name == "done":
                result = tool_args.get("result", "pass")
                summary = tool_args.get("summary", "")
                status = StepStatus.PASSED if result == "pass" else StepStatus.FAILED
                _record_step(run, iteration, tool_name, tool_args, status,
                             on_step_complete, screenshot_b64, reasoning)
                # Pad results so dashboard has a result for every compiled step
                _pad_remaining_steps(run, status, on_step_complete, last_screenshot_b64)
                run.status = RunStatus.COMPLETED if result == "pass" else RunStatus.ABORTED
                run.status_message = summary
                logger.info("Agent done: %s — %s", result, summary)
                break

            if tool_name == "stuck":
                reason = tool_args.get("reason", "")
                _record_step(run, iteration, tool_name, tool_args, StepStatus.FAILED,
                             on_step_complete, screenshot_b64, reasoning)
                _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                run.status = RunStatus.ABORTED
                run.status_message = f"Stuck: {reason}"
                logger.info("Agent stuck: %s", reason)
                break

            # 6. Check tool execution result — fail on transport errors
            if tool_result in ("timeout", "failed"):
                _record_step(run, iteration, tool_name, tool_args, StepStatus.FAILED,
                             on_step_complete, screenshot_b64, reasoning)
                _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                run.status = RunStatus.ABORTED
                run.status_message = f"{tool_name} failed: {tool_result}"
                break

            # Non-terminal action succeeded
            _record_step(run, iteration, tool_name, tool_args, StepStatus.PASSED,
                         on_step_complete, screenshot_b64, reasoning)

        else:
            _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
            run.status = RunStatus.ABORTED
            run.status_message = f"Max iterations ({MAX_ITERATIONS}) reached"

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
        await ws_send({"type": "type_at", "step": iteration,
                       "x": 0, "y": 0, "value": text})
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
