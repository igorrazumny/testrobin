"""TestRobin Agent Orchestrator — AI agent with tools replaces rigid step executor.

The agent sees a screenshot + test case goal, decides what to do next using tools
(click, type, navigate, scroll, wait, done, stuck). No pre-compiled steps — the test
case text IS the goal. The AI adapts to screen state.

REQ-025: Agent-based test execution.
"""

import asyncio
import base64
import json
import logging
import os
import re
import struct
import typing
import time
from io import BytesIO

import requests
from PIL import Image  # top-level so missing deps fail fast

from backend.orchestrator import (
    ExecutionRun, RunStatus, StepResult, StepStatus,
    active_runs, _wait_for_message,
)
# REQ-434: provider-dispatch helper. Three OpenAI-direct call sites in this
# module (the agent vision call, the REQ-052 confirmation call, the REQ-428
# context-extraction call) all route through call_chat("agent", ...) so
# AGENT_PROVIDER + AGENT_MODEL env vars toggle openai|dashscope|redpill.
from backend.inference_provider import call_chat as _provider_call_chat
from backend.grid_grounding import locate_click_target  # REQ-542 grid-select grounding
from backend.generic_grounding import (  # REQ-545 continuous-grid generic grounder
    DEFAULTS as GG_DEFAULTS, GroundedClick, _grid_tile, ground_target,
    ground_at_cell, parse_grid_cell,  # REQ-555: ground at the agent-located mosaic cell
    scroll_outcome_from_result, scroll_x_from_capture, scroll_y_from_capture,
)
from backend.grid_render import b64_png  # REQ-554 mosaic tile encode
from backend.step_patterns import (
    is_click_on_input as _is_click_on_input,
    is_type_step as _is_type_step,
    merge_click_type_pairs,
)

logger = logging.getLogger("testrobin")


def _png_dimensions(png_bytes: bytes) -> tuple[int, int]:
    """REQ-048: parse PNG header to extract actual image dimensions.

    Zero-dep — PNG header layout is fixed:
    - 8-byte signature
    - 4-byte IHDR length
    - 4-byte 'IHDR'
    - 4-byte width (big-endian unsigned int)
    - 4-byte height (big-endian unsigned int)

    Returns (width, height) in pixels. Raises ValueError if the bytes
    don't begin with a valid PNG signature.
    """
    if len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG (bad signature)")
    width, height = struct.unpack(">II", png_bytes[16:24])
    return width, height


def _overlay_target_dot(png_bytes: bytes, x: int, y: int) -> bytes:
    """REQ-049: render a red ring at (x,y) on the screenshot for diagnostic
    evidence — answers "where did the AI think it was clicking?" in one glance.

    Uses Pillow if available (transitive dep via pdfplumber); returns the
    source bytes unchanged if PIL can't be imported (graceful no-op).
    Coordinates are in image-pixel space (same space the AI uses).
    Out-of-bounds (x,y) are clamped to the image edge.
    """
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        logger.warning("PIL not available; skipping REQ-049 target overlay")
        return png_bytes
    try:
        img = Image.open(BytesIO(png_bytes)).convert("RGBA")
        w, h = img.size
        # Clamp to image bounds — agent may hallucinate out-of-frame coords.
        cx = max(0, min(int(x), w - 1))
        cy = max(0, min(int(y), h - 1))
        draw = ImageDraw.Draw(img)
        # 20px diameter ring, 3px stroke, bright red.
        r = 10
        draw.ellipse((cx - r, cy - r, cx + r, cy + r),
                     outline=(255, 0, 0, 255), width=3)
        # Crosshair through center for sub-pixel precision visibility.
        draw.line((cx - r - 4, cy, cx - r, cy), fill=(255, 0, 0, 255), width=2)
        draw.line((cx + r, cy, cx + r + 4, cy), fill=(255, 0, 0, 255), width=2)
        draw.line((cx, cy - r - 4, cx, cy - r), fill=(255, 0, 0, 255), width=2)
        draw.line((cx, cy + r, cx, cy + r + 4), fill=(255, 0, 0, 255), width=2)
        out = BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()
    except Exception as exc:
        logger.warning("REQ-049 target overlay failed: %s", exc)
        return png_bytes


OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
AGENT_MODEL = os.getenv("AGENT_MODEL", "gpt-5.4")
# REQ-542: grid-select grounding for clicks. Default OFF — flip via cloudrun-env.yaml
# (GRID_GROUNDING_ENABLED=true) once validated. type_text keeps the legacy REQ-052 loop.
GRID_GROUNDING_ENABLED = os.getenv("GRID_GROUNDING_ENABLED", "false").lower().strip() in ("1", "true", "yes")
# REQ-542: bound consecutive NOT_VISIBLE re-scrolls per step so a
# persistently-invisible target fails fast instead of amplifying grounding
# calls across the full 10-attempt budget (caps worst-case API spend/latency).
GRID_NOT_VISIBLE_MAX = int(os.getenv("GRID_NOT_VISIBLE_MAX", "3"))


def _use_grid_grounding(tool_name: str) -> bool:
    """REQ-542: grid grounding applies to CLICK only — type_text keeps the legacy
    REQ-052 path even when the flag is ON. Testable routing predicate (reads the
    module flag at call time)."""
    return GRID_GROUNDING_ENABLED and tool_name == "click"


# REQ-545: generic continuous-grid grounder. Default OFF. Staged migration —
# route the BROKEN cases (type_text + matrix/off-screen) here first; simple
# visible-CTA clicks stay on the proven REQ-542 path until the post-demo collapse.
GENERIC_GROUNDING_ENABLED = os.getenv(
    "GENERIC_GROUNDING_ENABLED", "false").lower().strip() in ("1", "true", "yes")


def _use_generic_grounding(tool_name: str) -> bool:
    """REQ-548 routing: FLAG-GATED, not prose-based. The earlier keyword regex
    (`_GENERIC_MATRIX_RE`) misrouted by design — a "navigation ROW" link matched
    "row" and crashed. UI prose and matrix semantics share vocabulary, so prose
    is a terrible routing signal. When GENERIC_GROUNDING_ENABLED is on
    (a TEST flag = the staging gate), ALL clicks + type_text go to the generic
    grounder — matching REQ-545's "always build the full mosaic" end-state (a
    single-viewport page short-circuits to one tile, so simple clicks are cheap
    and still resolve via the same REQ-542 grounder underneath). Reads the flag
    at call time (testable)."""
    return GENERIC_GROUNDING_ENABLED and tool_name in ("click", "type_text")


async def _generic_capture(ws_send, ws_receive_queue, next_step, run,
                           *, attempts: int = 3, timeout: int = 15, label: str = "generic"):
    """REQ-547: capture a screenshot for the generic grounder's mosaic build.

    THE CONTRACT (extracted to module level so it is unit-testable — the gap that
    let the original typo ship): the extension replies to `take_screenshot` with
    msg type **`screenshot_result`** (NOT `screenshot`; the legacy vision path in
    orchestrator.py uses screenshot_result too), echoing the `step` we sent. We
    await that exact type + sub-step id, strip any `data:` prefix, and tolerate a
    genuinely-empty frame (extension no_test_tab / CDP null) via bounded retry,
    then FAIL LOUD. `next_step()` yields a unique sub-step id per request.

    REQ-549: returns (png_bytes, scroll_y|None) — the absolute window.scrollY of
    the frame (from screenshot_result), which the AI-driven grounder keys tiles by.
    """
    for att in range(attempts):
        s = next_step()
        await ws_send({"type": "take_screenshot", "step": s})
        d = await _wait_for_message("screenshot_result", s, ws_receive_queue,
                                    timeout=timeout, run=run)
        b = (d or {}).get("screenshot") or ""
        if "," in b:
            b = b.split(",", 1)[1]
        if b:
            # REQ-549: return the ABSOLUTE window.scrollY alongside the frame — the
            # grounder keys tiles by scrollY. screenshot_result nests it at
            # data.viewport.scrollY (content.js/background.js); _wait_for_message
            # returns the unwrapped `data`, so scroll_y_from_capture reads
            # d['viewport']['scrollY']. Live-retest fix 2026-06-04: the prior
            # d.get('scrollY') read top-level -> None -> first-frame anchor fail-loud.
            return base64.b64decode(b), scroll_y_from_capture(d)
        logger.warning("REQ-545 %s: empty screenshot (attempt %d/%d), retrying",
                       label, att + 1, attempts)
        await asyncio.sleep(0.4)
    raise RuntimeError(f"generic grounding: no screenshot after {attempts} attempts")


async def _generic_scroll(ws_send, ws_receive_queue, next_step, direction, run,
                          *, timeout: int = 10):
    """REQ-547: scroll for the generic grounder. Sends `scroll_viewport` and
    awaits `"scroll_result"` (echoing the sub-step id), mapping it via
    `scroll_outcome_from_result`. A timeout / no-reply maps to
    ScrollOutcome(method="none") (window not moved → the capture loop's AI
    edge-check decides). Extracted to module level so the contract is testable."""
    s = next_step()
    await ws_send({"type": "scroll_viewport", "step": s, "direction": direction})
    d = await _wait_for_message("scroll_result", s, ws_receive_queue,
                                timeout=timeout, run=run)
    return scroll_outcome_from_result(d)


def _focus_check_messages(frame_png: bytes, target: str) -> list[dict]:
    """REQ-548 #5: ask the model whether the TARGET field is now focused after
    the focus click (blinking caret / highlighted border), as a structured
    boolean. Name the target so it verifies the CORRECT field is
    focused, not just any field on the page."""
    b = base64.b64encode(frame_png).decode()
    q = (f"A click was just made on what should be the input for: {target}. Is "
         "THAT field now FOCUSED for typing — a blinking text cursor (caret) "
         "inside it, or a highlighted/active border on it? "
         'Reply with ONLY JSON: {"focused": true} or {"focused": false}.')
    return [{"role": "user", "content": [
        {"type": "text", "text": q},
        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b}",
                                            "detail": "high"}}]}]


def _parse_focus(text: str) -> bool | None:
    """Parse the focus-check reply -> bool, or None if unparseable (fail loud)."""
    if not text:
        return None
    # word boundary so "unfocused" can't match (which would invert it).
    m = re.search(r'\b"?focused"?\s*[:=]\s*(true|false)', text, re.I)
    if m:
        return m.group(1).lower() == "true"
    low = text.strip().lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    return None


def _grid_click_feedback(x: int, y: int) -> str:
    """REQ-544: confident click-result message for the agent's tool-history.
    The reasoning telemetry showed the agent doubts its own grid click ("my
    click may have missed" / "the screenshot may be stale") and loops instead
    of done(pass) after a modal it clicked has closed. With grid grounding we
    KNOW the click landed at a precise pixel, so we tell the agent so."""
    return (f"click DISPATCHED at the pixel you selected ({x},{y}) — it executed "
            "at that exact grid-resolved coordinate. The screenshot you see NEXT is "
            "the FRESH page state immediately after this click; it is NOT stale. "
            "Any marker/dot/circle you see in a screenshot is a post-action indicator "
            "of where you clicked — it is NOT a sign the frame is old or pre-click. "
            "If the element/dialog you clicked is no longer present in that "
            "screenshot, your click dismissed/activated it and the action "
            "SUCCEEDED — call done(result=pass) if this completes the step; do NOT "
            "re-click or keep searching for the vanished element. (If instead the "
            "target is still visible and unchanged, the click may not have "
            "registered — you may retry.)")


def _record_click_result(grid_clicked: bool, grid_click_xy, tool_result):
    """REQ-544: choose the tool-history result string for a click attempt. For a
    grid-resolved click that DISPATCHED (allow-list `== "done"`, NOT a deny-list,
    so a future result state can't be mistaken for success), return the confident
    feedback; otherwise the raw result (failures/timeouts stay raw). Pure +
    testable; the result string is consumed only by the LLM-facing tool-history,
    never parsed programmatically."""
    if grid_clicked and grid_click_xy is not None and tool_result == "done":
        return _grid_click_feedback(*grid_click_xy)
    return tool_result


def _grid_decision(gres) -> str:
    """REQ-542: map a grid GroundResult to an orchestrator action. Pure +
    unit-testable so the click-path branching is covered without the full
    async run harness. Returns 'click' (use gres.pixel), 'scroll' (target not
    visible — hint + retry), or 'fail' (abort the step loudly)."""
    if gres is None:
        return "fail"
    if gres.abstain == "NOT_VISIBLE":
        return "scroll"
    return "click" if gres.ok else "fail"
MAX_ITERATIONS = 50

# REQ-036: closed enumeration of verification_method values. Every step
# result MUST carry one of these so ALCOA+ auditors can distinguish how a
# given PASS / FAIL / SKIPPED was reached.
VERIFICATION_METHODS = {
    "agent_done_pass",         # agent called done(result="pass")
    "agent_done_fail",         # agent called done(result="fail")
    "agent_stuck",             # agent called stuck(reason=...)
    "optimistic_focus",        # REQ-035 — click-on-input passed without visual verify
    "screenshot_timeout",      # extension didn't return screenshot in 15s
    "ai_error",                # OpenAI call failed
    "max_attempts",            # step exhausted 5 iterations
    "aborted_by_user",         # Stop Run pressed
    "padded_skipped",          # _pad_remaining_steps with FAILED/ABORTED terminal
    "padded_passed",           # _pad_remaining_steps with PASSED terminal
    "confirmation_unverified", # REQ-052 — pre-click confirmation loop exhausted
                               # N rounds without the AI confirming the marker
                               # lands on the intended target. We did NOT click.
    "grid_unverified",         # REQ-542 — grid-select grounding failed (AMBIGUOUS,
                               # circuit breaker, or error). We did NOT click.
    "capture_invalid",         # REQ-554 — a capture lacked the scrollY needed to anchor the
                               # mosaic grid (data-contract failure, NOT a transport timeout).
}

# REQ-052: maximum pre-click confirmation rounds (initial + N adjusts).
# N=2 (initial proposal + 2 corrections). Anything
# beyond this indicates fundamental UI-recognition failure; more rounds
# waste tokens without helping.
# REQ-429: bumped 2→5 (2026-05-24). With REQ-428 context, AI may need 2-3
# adjusts to converge on a matrix column. Bounded cost (matrix/confused only).
MAX_CONFIRMATION_ROUNDS = 8  # REQ-452 bumped 5 → 8 for tight visual targets like rating stars

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "click",
            "description": "Click at coordinates on the page. Use for buttons, links, inputs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "X coordinate in SCREENSHOT pixel space (REQ-048 — coordinates match the image you are looking at, not browser viewport)"},
                    "y": {"type": "integer", "description": "Y coordinate in SCREENSHOT pixel space (REQ-048)"},
                    "description": {"type": "string", "description": "What you're clicking"},
                    "cell": {"type": "string", "description": "REQ-555: for a target in a MATRIX or TABLE, the grid CELL you read for it on the mosaic — column letter + global row number, e.g. \"H15\". Grounding then refines AT the cell you already located instead of re-searching the page. Omit for a simple, fully-visible target."},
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
                    "x": {"type": "integer", "description": "Optional X coord (SCREENSHOT pixel space, REQ-048) of the input to focus before typing"},
                    "y": {"type": "integer", "description": "Optional Y coord (SCREENSHOT pixel space, REQ-048) of the input to focus before typing"},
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
    # REQ-528 (2026-05-31): get_focused_element tool removed — vision-only
    # architecture per REQ-529 forbids DOM queries. Focus/input state must
    # be inferred from the screenshot like every other property.
]

# ── REQ-551: two-phase step loop (ACT → VERIFY) ──────────────────────────────
# ACT phase: the model takes exactly ONE action. NO `done` tool — the model
# cannot end the step here, only act. VERIFY phase: a SEPARATE call with NO
# action tools — the model can only render a verdict, so it physically cannot
# re-click and toggle off its own correct action (the structural fix).
_MUTATING_TOOLS = frozenset({"click", "type_text", "navigate"})
# Only these may loop back to ACT on a `retry` verdict (positive allow-list):
# a mutating action (or any unexpected tool) is NEVER retried — a second click toggles a
# checkbox OFF / double-submits. ONLY scroll/wait are retryable: each changes what's on
# screen, so a re-ACT sees a DIFFERENT state. `skip` is deliberately NOT here:
# a skip leaves the screenshot UNCHANGED, so a skip↔retry disagreement would deadlock on
# the identical state and burn the budget — a skip VERIFY won't confirm just FAILS.
_RETRYABLE_TOOLS = frozenset({"scroll", "wait"})

# REQ-553: pure-NAVIGATION actions only REPOSITION the view — they can never complete or
# fail a click/type step, so they SKIP the VERIFY phase and loop straight back to ACT (the
# next ACT acts on the now-revealed target). This restores the pre-two-phase scroll-then-
# click flow and removes the unreliable VERIFY-after-scroll that aborted step 9 in prod.
_NAV_TOOLS = frozenset({"scroll", "wait"})
# Per-step loop budget. With scroll/wait skipping VERIFY and a mutating action being terminal
# (one VERIFY → pass/fail, never a destructive retry), this is effectively a NAVIGATION
# budget bounding runaway scrolling before the step's single mutating action (REQ-553).
_STEP_MAX_CYCLES = max(1, int(os.getenv("STEP_MAX_CYCLES", "8")))  # >=1 (a 0/-1 override would empty the loop)
# REQ-557: seconds to keep the live click marker on screen after a click before control
# returns and the next (marker-clearing) capture fires — so a human watching the run actually SEES
# where each click landed (the verify capture would otherwise erase it in a sub-second flash). Env-
# tunable; set to 0 to disable the dwell (the marker still shows, just isn't held).
_LIVE_MARKER_DWELL_S = max(0.0, float(os.getenv("LIVE_MARKER_DWELL_S", "1.0")))
# px tolerance for treating two captures as the SAME accumulated view (REQ-554). Kept
# SMALL — it only absorbs sub-pixel/rounding/devicePixelRatio noise at one scroll position; a
# real scroll moves far more, so this can never swallow an intentional (even a few-px) move. NOT
# a row-height, which would discard a deliberate nudge that reveals a clipped header.
_ACT_DEDUP_EPS = 2


def _verify_outcome(verdict: str, action_tool: str) -> str:
    """REQ-551 retry policy as a PURE, testable function. Given the VERIFY verdict and the
    ACT tool just executed, return 'pass' | 'fail' | 'retry'. done_pass→pass, done_fail→
    fail; anything else (retry, OR an unparseable/missing verdict because the verify call
    or capture FAILED) → 'retry' ONLY for a non-destructive scroll/wait, else 'fail'. So a
    failed verify on a mutating action force-FAILS — it never silently re-acts on an
    already-mutated state."""
    if verdict == "done_pass":
        return "pass"
    if verdict == "done_fail":
        return "fail"
    return "retry" if action_tool in _RETRYABLE_TOOLS else "fail"


# Build ACT_TOOLS from an explicit ALLOW-LIST (not an "all-but-done" denylist) so a
# tool later added to TOOLS — especially a verdict tool — can never silently leak into the ACT
# phase and break the prompt contract. These names are exactly what ACT_PROMPT advertises.
_ACT_TOOL_NAMES = frozenset({"click", "type_text", "scroll", "wait", "navigate", "stuck"})
ACT_TOOLS = [t for t in TOOLS if t["function"]["name"] in _ACT_TOOL_NAMES] + [
    {"type": "function", "function": {
        "name": "skip",
        "description": "The step's target is ALREADY in the required state (e.g. the checkbox you were told to check is ALREADY checked) — take NO action. Use ONLY when the desired state already holds and acting would UNDO it.",
        "parameters": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "What you see that shows the desired state already holds"}},
            "required": ["reason"]}}},
]
VERIFY_TOOLS = [
    {"type": "function", "function": {
        "name": "done_pass",
        "description": "The step is satisfied — the screenshot shows the required end-state.",
        "parameters": {"type": "object", "properties": {
            "summary": {"type": "string", "description": "What you see that confirms the step is done"}},
            "required": ["summary"]}}},
    {"type": "function", "function": {
        "name": "done_fail",
        "description": "The step is NOT satisfied and cannot be — the screenshot shows the wrong outcome (e.g. a different control was affected).",
        "parameters": {"type": "object", "properties": {
            "summary": {"type": "string", "description": "What is wrong"}},
            "required": ["summary"]}}},
    {"type": "function", "function": {
        "name": "retry",
        "description": "The action did not land yet and another non-mutating attempt could help (e.g. the target was still off-screen and needs another scroll, or the page is still loading).",
        "parameters": {"type": "object", "properties": {
            "reason": {"type": "string", "description": "Why a retry is warranted"}},
            "required": ["reason"]}}},
]

ACT_PROMPT = """You are a test execution agent. You see ONE OR MORE screenshots of a web page, arranged as a MOSAIC on a SHARED continuous grid. Each screenshot is labeled with its scroll position, and the GRID LABELS CONTINUE ACROSS the screenshots in BOTH directions — a given ROW number and COLUMN letter mean the SAME place on the page in every screenshot. As you scroll (up, down, left, or right), more screenshots are ADDED and you KEEP all of them, so you can read information from one screenshot and the target from another (e.g. a table's COLUMN HEADER in one screenshot and the target ROW in another). Take ONE action toward the CURRENT STEP.

CURRENT STEP:
{step_text}

RULES:
- Take exactly ONE action toward this step, then stop. Do not try to verify it — that happens separately.
- To click something, call click(description="<the thing>"). Your click is GRID-RESOLVED to the exact pixel from your description — you do NOT need pixel-perfect coordinates; describe the target clearly (include its row + column/label for a matrix or table).
- For a target in a MATRIX or TABLE (identified by BOTH a row AND a column), ALSO pass cell="<column letter><global row number>" — the grid cell you read for that target on the mosaic (e.g. if the BCSQLS row × the Rarely column meet at column H, row 15, pass cell="H15"). You read the column letter from the header and the row number from the grid; naming the cell makes the click land EXACTLY where you located it. You already did the correlation — commit to it with the cell.
- To type, call type_text(text="<exact text>", description="<the field>"). Type the EXACT text; do not substitute.
- If you cannot YET see everything you need to identify the target, call scroll(direction) to ADD another screenshot to the mosaic — your previous screenshots are KEPT, so scrolling never loses what you already saw. Use it to bring the missing part (the column header, or the target row) into the mosaic; then click once you can identify the cell. Do NOT scroll back and forth — each new view is added to what you already have.
- If the page is loading, call wait(seconds).
- If the step's target is ALREADY in the required state (e.g. the checkbox is already checked), call skip(reason) — do NOT click it, because clicking would UNDO it (toggle it off).
- If you genuinely cannot proceed, call stuck(reason).
You have these tools only: click, type_text, scroll, wait, navigate, skip, stuck. There is NO "done" tool here — you only act."""


# REQ-554: each accumulated view is stored with the data needed to grid it correctly on
# its OWN terms — its scroll position AND the size it was captured at — so the shared grid
# stays right even if the viewport changes between moves.
class _ActTile(typing.NamedTuple):
    b64: str
    scroll_x: int
    scroll_y: int
    img_w: int
    img_h: int


def _grid_act_tile(tile: "_ActTile", ref_img_h: int, ref_img_w: int) -> str:
    """REQ-554: render the CONTINUOUS grid (REQ-549 `_grid_tile`) on one accumulated ACT
    view, anchored to its absolute (scroll_x, scroll_y) so row AND column labels mean the
    same place in every tile of the per-step mosaic (the model can correlate e.g. a header
    in one tile with a target row in another). `cell_h` is derived from a SHARED
    reference height (`ref_img_h` = the step's FIRST/anchor view), NOT each tile's own — so the
    same absolute scroll_y maps to the SAME row label on EVERY tile and labels stay continuous
    across the mosaic even if the viewport changes mid-step. Views in a step share the viewport
    size in practice, so ref == own in the common case. BOTH axes use the shared reference:
    cell_h = ref_img_h/crows and cell_w = ref_img_w/ccols (symmetric). Returns base64 PNG."""
    crows, ccols = GG_DEFAULTS["coarse_rows"], GG_DEFAULTS["coarse_cols"]
    cell_h = ref_img_h / crows
    cell_w = ref_img_w / ccols                          # Shared X scale, symmetric with Y
    gridded, _, _ = _grid_tile(base64.b64decode(tile.b64), ccols, crows, cell_h,
                               int(tile.scroll_y), GG_DEFAULTS["no_resize_long_edge"],
                               GG_DEFAULTS["no_resize_megapixels"], scroll_x=int(tile.scroll_x),
                               cell_w=cell_w)
    return b64_png(gridded)


def _accumulate_act_tile(act_tiles: dict, anchor: tuple | None, ss_data: dict, b64: str,
                         img_w: int, img_h: int, eps: int) -> tuple:
    """REQ-554: add this captured view to the per-step mosaic and return the step's ANCHOR
    dimensions (img_h, img_w). The anchor is the CHRONOLOGICALLY-FIRST view (criterion
    3 — the shared grid scale is the first view, NOT whichever ends up top-left after a scroll up
    or left). FAILS LOUD on a genuinely-missing scrollY (it anchors the grid — criterion 6).
    Collapses ALL near-duplicate positions within `eps` (criterion 4). No eviction (bounded by
    the loop). Pure + behaviorally testable."""
    sy = scroll_y_from_capture(ss_data)
    if sy is None:
        raise ValueError("capture missing scrollY — cannot anchor the mosaic grid")
    sy, sx = int(sy), scroll_x_from_capture(ss_data)
    for k in [k for k in act_tiles
              if abs(k[0] - sy) <= eps and abs(k[1] - sx) <= eps]:
        del act_tiles[k]
    act_tiles[(sy, sx)] = _ActTile(b64, sx, sy, img_w, img_h)
    return anchor if anchor is not None else (img_h, img_w)


def _act_user_content(tiles: dict, safe_step: str, anchor: tuple) -> list[dict]:
    """REQ-554: build the ACT user-message content from ALL accumulated views for the step.
    Every gathered view is included (sorted top→bottom, left→right) on the shared continuous
    grid, so the model holds everything it has explored in ONE call. Pure + behavioral-test-
    able: N accumulated views -> N image parts."""
    ordered = sorted(tiles.items())                    # key=(scroll_y, scroll_x) -> _ActTile
    # The SHARED cell-scale reference is the CHRONOLOGICAL anchor view's size (passed
    # in), so labels stay continuous even if the agent scrolls up/left (which would change the
    # top-left view). Both axes anchored to the same document scale (criterion 3).
    ref_h, ref_w = anchor if anchor else (1, 1)
    content = [{"type": "text", "text": (
        f"Take ONE action toward this step: {safe_step}\n"
        f"Below are the {len(ordered)} screenshot(s) you have gathered so far for this step, "
        f"placed on one shared grid (row AND column labels continue across them).")}]
    for (_sy, _sx), _tile in ordered:
        # No Silent Defaults: do NOT fall back to an UN-gridded screenshot on a
        # render failure — an image with no coordinate grid would make the model hallucinate a
        # click. A tile that cannot be gridded is a real fault; let it raise (fail loud).
        _img = _grid_act_tile(_tile, ref_h, ref_w)
        content.append({"type": "text", "text": f"— screenshot at scroll position X={_sx}, Y={_sy}:"})
        # REQ-048: detail:"high" preserves small-target precision.
        content.append({"type": "image_url", "image_url": {
            "url": f"data:image/png;base64,{_img}", "detail": "high"}})
    return content


def _req555_locate(tool_args, act_anchor: tuple | None) -> tuple | None:
    """REQ-555: if a click carries an agent-located mosaic CELL (column letter + global row, e.g.
    "H15"), map it to (col, grow, cell_w, cell_h) on the SHARED anchor grid so the orchestrator
    can ground AT that cell (no re-exploration) instead of running ground_target's navigation.
    Returns None when there is NO usable cell — no `cell` arg, an unparseable/out-of-range cell,
    or no mosaic anchor yet — in which case the caller uses the legacy path (and logs loudly when
    a cell WAS supplied but is unusable, so a malformed cell never SILENTLY degrades to the re-
    exploring path). cell_w/cell_h come from the chronological anchor view (REQ-554 grid scale).
    Pure + unit-testable (covers the orchestrator routing branch)."""
    if act_anchor is None:
        return None
    cell = parse_grid_cell(tool_args.get("cell") if isinstance(tool_args, dict) else None,
                           GG_DEFAULTS["coarse_cols"])
    if cell is None:
        return None
    col, grow = cell
    anchor_h, anchor_w = act_anchor
    return (col, grow,
            anchor_w / GG_DEFAULTS["coarse_cols"],
            anchor_h / GG_DEFAULTS["coarse_rows"])


async def _reask_act_cell(messages: list, step_tools, bad_cell, act_anchor: tuple | None,
                          step_label: str) -> tuple | None:
    """REQ-555 (2026-06-06): the agent named a matrix CELL but it was unusable. Re-ask the
    ACT model ONCE for a valid grid cell (a forgiving
    re-ask, NOT a hard fail on the first bad reply, and NOT a silent fallback to ground_target's
    re-exploration which is the exact bug REQ-555 fixes), then map it via _req555_locate. Returns
    the located (col, grow, cell_w, cell_h) tuple on success, or None — in which case the caller
    fails loud (criterion 5: no silent wrong-cell click). Reuses the same provider dispatch +
    tolerant arg parser as the main ACT call so the re-ask behaves identically."""
    # OpenAI message-sequence safety: build the re-ask from ONLY the system + user
    # turns (the step text + the mosaic images), dropping any assistant/tool turns. Appending a
    # user message right after an assistant `tool_calls` turn WITHOUT an intervening tool result
    # is an HTTP 400. The ACT loop currently passes [system, user] (no assistant turn), but
    # filtering makes this robust if that ever changes.
    clarify = [m for m in messages if m.get("role") in ("system", "user")]
    clarify = clarify + [{"role": "user", "content": (
        f"Your click named cell={bad_cell!r}, which is not a valid grid cell. Name the cell as a "
        f"column LETTER followed by the GLOBAL ROW NUMBER you read on the grid (for example "
        f"\"H15\"): the column letter from the header, the row number from the target row. Re-issue "
        f"the SAME click with a valid cell.")}]

    def _call():
        r = _provider_call_chat("agent", clarify, tools=step_tools,
                                max_completion_tokens=500, timeout=60)
        r.raise_for_status()
        return r.json()
    try:
        data = await asyncio.to_thread(_call)
    except Exception as exc:
        logger.warning("%s REQ-555 cell re-ask call failed: %s", step_label, exc)
        return None
    tcs = (data.get("choices", [{}])[0].get("message", {}) or {}).get("tool_calls", []) or []
    if not tcs:
        logger.info("%s REQ-555 cell re-ask returned no tool call", step_label)
        return None
    tc = tcs[0]
    if tc.get("function", {}).get("name") != "click":
        # A re-ask that returns a non-click tool (e.g. scroll) carries no cell — don't
        # try to map it; fail loud upstream.
        logger.info("%s REQ-555 cell re-ask returned %r, not click", step_label,
                    tc.get("function", {}).get("name"))
        return None
    args = _parse_tool_args_tolerant(
        tc.get("function", {}).get("arguments", "") or "") or {}
    return _req555_locate(args, act_anchor)


VERIFY_PROMPT = """You are verifying ONE test step. You see the screenshot AFTER the action was taken.

CURRENT STEP:
{step_text}

ACTION JUST TAKEN: {action}

Judge the END-STATE: does this screenshot show what the step required?
- If yes → call done_pass(summary) — describe what confirms it.
- A checkbox/radio/toggle you just clicked is CORRECT if it now shows selected; a small or subtle checkmark still counts — TRUST a precise grid click, do NOT fail on a faint mark.
- If the step's action was meant to DISMISS a dialog/modal/popup, the step is DONE once the dialog is GONE — verify the dialog is no longer visible, NOT whether the button still exists.
- If you can POSITIVELY see the wrong outcome (a DIFFERENT control/row/column was affected, the wrong text) → call done_fail(summary).
- ONLY if the action plainly hasn't landed yet AND another non-mutating attempt (scroll to bring the target on-screen, or wait for loading) could help → call retry(reason). Do NOT call retry just because a result is subtle.
You have these tools only: done_pass, done_fail, retry. You CANNOT click or act here — only render the verdict."""

STEP_PROMPT = """You are an intelligent test execution agent. You see a screenshot of a web page. Execute the CURRENT STEP below.

DIRTY ENVIRONMENT: The page may contain content from previous sessions. Ignore it. Only act on what YOU are told to do NOW. EXCEPTION: any tool calls in the conversation history above ARE YOUR OWN prior actions for this step — their effects on the page are NOT dirty environment, they are the result of what you just did.

CURRENT STEP:
{step_text}

WHAT YOU DID IN PREVIOUS STEPS (for context):
{history}

RULES:
- Execute THIS STEP only. You don't know what comes next.
- Type the EXACT text specified. Do NOT substitute.
- To type into an input field, call type_text(x, y, text) ONCE — this clicks at (x,y) to focus then types in one atomic action. Do NOT call click() first; that creates a sequence the system can't reliably verify (focus state is not always visible in screenshots).
- Screenshots CAN BE AMBIGUOUS. You are looking at a static image — cursor blink isn't captured, dynamic state isn't always reflected, and visual elements can be hidden below the fold. **If the named target (text, label, button) is not CLEARLY VISIBLE in the current screenshot, you MUST scroll() before attempting to click.** Do NOT guess coordinates for elements you can't see. Do NOT assume an off-screen element is at a particular location. If after scrolling the target is still not visible, scroll again — repeat until you see it OR you've reached the bottom of the page (in which case the step is failing, call done(result="fail") with a summary explaining the target wasn't found).
- For focus/input state queries, the screenshot is your only signal — cursor caret, field highlight, and displayed value tell you what's focused. Treat ambiguous-looking inputs as potentially un-focused and use type_text to atomic-click+type rather than separate click+type sequences. (Architectural note: there is no DOM tool — REQ-528 / REQ-529 vision-only architecture.)
- If the page is loading, use wait().
- If you can't find an element, try scrolling. This is not optional — clicking on a "best guess" coordinate for an element you don't see in the screenshot is FORBIDDEN.
- Prior tool calls visible in the conversation history HAVE happened. If the page now reflects the requested state, call done(result="pass") — do not retry the same action with slightly different coordinates.
- REQ-435 anti-loop rule (open-model adaptation): If you ALREADY called navigate(url=...) earlier in this step and the most recent screenshot shows the page LOADED (any real URL, not about:blank), you MUST call done(result="pass") now. Re-emitting navigate when it already succeeded is FORBIDDEN. Same rule for wait: if you already called wait() and the page is now loaded, call done(pass).
- REQ-044: For clicks on checkboxes, radio buttons, toggles, or star ratings, the post-click screenshot MUST show a visible state-change indicator at the click location (checkmark inside the box, filled/highlighted radio dot, color change, highlighted star). The extension's "done" response only confirms the click was dispatched — it does NOT confirm the click landed on the target. If the screenshot at the target location looks visually identical to the pre-click state (empty checkbox, unfilled radio, unhighlighted star), the click MISSED. Do NOT call done(result="pass"). Retry click_at with adjusted coordinates (typically aim closer to the center of the small control, not the surrounding label/padding), or call done(result="fail") if you've exhausted reasonable retries. **This rule OVERRIDES the preceding "do not retry the same action with slightly different coordinates" rule whenever a checkbox/radio/toggle/star click produced no visible state change** — in that specific case retrying with adjusted coords IS the correct response. The "do not retry" rule applies only when the requested state IS already reflected in the screenshot. This rule does NOT apply to text-input focus clicks (which are merged into type_text per REQ-033) — only to controls whose selected state IS visually verifiable.
- When done with this step, call done(result="pass", summary="what happened").
- If this step failed or you can't do it, call done(result="fail", summary="what went wrong").
- Call stuck(reason="...") if you tried and can't proceed.

COORDINATES (REQ-048): The screenshot you see is exactly {image_width}×{image_height} pixels. Return click coordinates IN THIS SCREENSHOT'S PIXEL SPACE — same coordinate system as the image you are looking at. Do not convert to CSS pixels or browser viewport pixels; the backend handles that conversion. Aim for the center of target elements.
"""


_MAX_ARG_VALUE_LEN = 200  # cap per-arg-value length in prompt to bound bloat


def _truncate(value, limit=_MAX_ARG_VALUE_LEN):
    """Truncate a repr'd value to limit chars, appending an ellipsis marker."""
    s = repr(value)
    if len(s) <= limit:
        return s
    return s[:limit] + "…(truncated)"


def _coerce_coord(value, default=0):
    """REQ-440: coerce a tool-call coord value to a scalar int.

    Qwen2.5-VL-32B occasionally emits coordinates as a single-element list
    — `"x": [753]` instead of `"x": 753`. The downstream `int(ai_x)` call
    in _confirm_click_position then crashes with
    "int() argument must be a string, a bytes-like object or a real
    number, not 'list'", aborting the run mid-click.

    Coercion rules:
      - int / float                  → int()
      - str (numeric)                → int(str)
      - [N] / (N,) single-element    → int(N)  ← the Qwen quirk
      - [N, M, ...] multi-element    → int(N)  (first element, with INFO log)
      - anything else                → default

    Logs a quirk-fired warning when a list is unwrapped so we have
    visibility into how often this fires in prod.
    """
    try:
        if isinstance(value, bool):
            return default  # bool is a subclass of int; reject explicitly
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, (list, tuple)):
            if not value:
                return default
            if len(value) > 1:
                logger.warning(
                    "REQ-440 coord_coerce list-with-%d-elements taking first: %r",
                    len(value), value[:5],
                )
            else:
                logger.info("REQ-440 coord_coerce list→scalar %r → %s",
                            value, value[0])
            return _coerce_coord(value[0], default)
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.lstrip("-").isdigit():
                return int(stripped)
            try:
                return int(float(stripped))
            except (ValueError, TypeError):
                return default
        return default
    except (TypeError, ValueError):
        return default


def _parse_tool_args_tolerant(raw_args):
    """REQ-439: parse OpenAI tool-call `arguments` JSON with heuristic
    repair for observed Qwen-VL quirks.

    Strict `json.loads` first — OpenAI/GPT-5.4 always succeeds here so
    the slow path never runs for the default provider. On JSONDecodeError
    apply ordered repairs:

    1. Trailing `]}` → `}` (the dominant Qwen2.5-VL-32B bug observed
       2026-05-25 at REQ-437 diagnostic deploy: model emits
       `{"x": 753, "y": 524]}` where it should emit `{"x": 753, "y": 524}`)
    2. Trailing `]` → `}` when braces dominate (`{` count > `[` count) —
       same quirk without the extra trailing brace.

    Each repair attempt logs the before/after at INFO so we have
    visibility into how often Qwen quirks fire.

    Returns the parsed dict on success, or None on truly unparseable
    input (caller falls through to existing retry path).
    """
    if not raw_args or not isinstance(raw_args, str):
        return None
    try:
        return json.loads(raw_args)
    except (json.JSONDecodeError, TypeError):
        pass
    s = raw_args.strip()
    # Quirk 1: trailing `]}` → `}` (most common Qwen-VL pattern)
    if s.endswith("]}"):
        candidate = s[:-2] + "}"
        try:
            parsed = json.loads(candidate)
            logger.info("REQ-439 tool_args_repaired ]}→} raw_tail=%r → %r",
                        s[-12:], candidate[-12:])
            return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    # Quirk 2: trailing `]` → `}` when the args look like a dominant object
    if s.endswith("]") and s.count("{") > s.count("["):
        candidate = s[:-1] + "}"
        try:
            parsed = json.loads(candidate)
            logger.info("REQ-439 tool_args_repaired ]→} raw_tail=%r → %r",
                        s[-12:], candidate[-12:])
            return parsed
        except (json.JSONDecodeError, TypeError):
            pass
    return None


def _format_step_actions(actions):
    """Format per-step action log for the agent prompt (REQ-032 — legacy).

    REQ-435 superseded the in-prompt rendering with proper role:"tool"
    messages (see _build_tool_history_messages). This stringified form is
    retained ONLY for diagnostic logging (error reports).
    Not injected into the prompt anymore.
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


def _build_tool_history_messages(actions):
    """REQ-435 fix (a): emit per-step action history as proper
    role:"assistant"+tool_calls / role:"tool" message pairs.

    Open vision models (Qwen-VL family) were fine-tuned to consume tool
    results in this OpenAI-native format. The previous design stringified
    actions into the system prompt — GPT-5.4 tolerated it via RLHF, but
    Qwen-VL ignored it and looped on the strongest lexical match (the
    navigate-loop failure observed 2026-05-25).

    actions: list of (tool_name, tool_args_dict, result_str) tuples (same
    shape produced by the existing agent loop step_actions list).

    Returns a list of OpenAI-style message dicts:
      [{"role": "assistant", "content": None,
        "tool_calls": [{"id": "call_N", "type": "function",
                        "function": {"name": "...", "arguments": "<json>"}}]},
       {"role": "tool", "tool_call_id": "call_N", "content": "<result_str>"}]

    Empty list when no prior actions in this step.
    """
    if not actions:
        return []
    messages = []
    for i, (tool_name, tool_args, result) in enumerate(actions):
        if not isinstance(tool_args, dict):
            tool_args = {}
        # OpenAI tool-call schema: arguments is a JSON string, not an object.
        try:
            args_json = json.dumps(tool_args)
        except (TypeError, ValueError):
            # Defensive: if a value isn't JSON-serializable, fall back to repr.
            args_json = json.dumps({k: repr(v) for k, v in tool_args.items()})
        call_id = f"call_{i + 1}"
        messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": tool_name, "arguments": args_json},
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": str(result) if result is not None else "no_result",
        })
    return messages


# REQ-435 fix (b): per-step TOOLS restriction — reduce open-model lexical
# bias toward the first/strongest matching tool. Heuristic on the leading
# verb of step_text. `done` and `stuck` are always available so the agent
# can always exit cleanly.
_STEP_TOOL_PROFILES = {
    "navigate": ("navigate", "wait"),  # REQ-448: wait for post-navigate load
    "wait":     ("wait",),  # REQ-528: get_focused_element removed
    # REQ-448: wait MUST be in click/type profiles —
    # SPA transitions, animations, lazy loads all need the model to
    # `wait()` before next action. Stripping it (REQ-435 original) forced
    # the model to use `scroll` as a "fake wait" which is exactly the
    # failure mode REQ-436 ran into. Adding wait back closes that loop.
    "click":    ("click", "type_text", "scroll", "wait"),
    "type":     ("type_text", "click", "scroll", "wait"),
    "scroll":   ("scroll", "wait"),
    "verify":   ("wait",),  # REQ-528: get_focused_element removed; vision-only verify
}


# REQ-436 fix: per-step-type minimal system prompts. The full STEP_PROMPT
# (1.5KB, multi-rule, REQ-044 / REQ-035 / etc.) is GPT-tuned and confuses
# open Qwen-VL's instruction-following. Direct-probe diagnostic 2026-05-25
# proved: same screenshot + 3-tool array + tool history with a 200-token
# minimal prompt → correct done(pass); same content with full STEP_PROMPT
# → navigate-loop. Heuristic on leading verb (same as _tools_for_step).
# Coordinate-space rule (REQ-048) is non-negotiable in click/type profiles.
# Default falls back to full STEP_PROMPT for unknown verbs (existing
# behaviour preserved on edge cases).

_NAVIGATE_PROMPT = """You are a test execution agent. You see a screenshot.

RULE: If you already called navigate() this step and the screenshot shows the page LOADED (any real URL, not about:blank), call done(result="pass"). Re-emitting navigate is FORBIDDEN.

STEP: {step_text}"""


_WAIT_PROMPT = """You are a test execution agent. You see a screenshot.

Call wait(seconds=N) if the page is still loading or content is streaming.
If the screenshot already shows the expected state, call done(result="pass").
For focus/input state queries, look at the screenshot — cursor caret + field highlight tell you what's focused.

STEP: {step_text}"""


_CLICK_PROMPT = """You are a test execution agent. You see a screenshot {image_width}×{image_height} pixels.

Click at the right pixel coordinates IN THIS SCREENSHOT'S PIXEL SPACE (REQ-048 — same coordinate system as the image, not browser viewport; backend handles CSS translation). Aim for the center of target elements.

For checkboxes, radio buttons, toggles, or star ratings: the post-click screenshot MUST show the visible state-change indicator (checkmark, filled dot, color change, highlighted star) at the click location. If the screenshot after a click looks identical to before, the click MISSED — retry click() with adjusted coordinates (closer to control center). If the click landed and the state changed, call done(result="pass").

If the target element is off-screen, call scroll(direction=...) first.

STEP: {step_text}"""


_TYPE_PROMPT = """You are a test execution agent. You see a screenshot {image_width}×{image_height} pixels.

Call type_text(x, y, text) ONCE — this is atomic click+type (clicks at (x,y) to focus, then types). Do NOT call click() first. Coordinates in image-pixel space (REQ-048).

Type the EXACT text specified in the step. Do NOT substitute words.

If the screenshot after typing shows the requested text in the input, call done(result="pass"). If the input target is off-screen, call scroll() first.

STEP: {step_text}"""


_SCROLL_PROMPT = """You are a test execution agent. You see a screenshot.

Call scroll(direction=...) to bring the target element into view. After scrolling, if the expected element is now visible call done(result="pass"); otherwise scroll again.

STEP: {step_text}"""


_STEP_PROMPT_BY_VERB = {
    "navigate": _NAVIGATE_PROMPT,
    "wait":     _WAIT_PROMPT,
    "click":    _CLICK_PROMPT,
    "type":     _TYPE_PROMPT,
    "scroll":   _SCROLL_PROMPT,
}


def _step_prompt_for(step_text, image_width, image_height, history_text=""):
    """REQ-436 + REQ-447: per-provider system prompt selection.

    REQ-436 introduced per-step-type minimal prompts because open Qwen-VL
    models couldn't parse the full multi-rule STEP_PROMPT (direct-probe
    diagnostic 2026-05-25). But REQ-444 validation found the minimal
    prompt regressed GPT-5.4 on a corner case (step 6 BCSQLS Rarely:
    scroll-then-done(pass) without clicking — the dense full prompt's
    implicit "do all steps" framing was lost).

    REQ-447 split: AGENT_PROVIDER=openai gets the FULL STEP_PROMPT
    (yesterday's known-good baseline). Any other provider gets the
    minimal per-step-type diet (today's open-model unblock). Zero
    regression for GPT-5.4; preserves the open-model breakthrough.

    REQ-445 orchestrator click-guard stays as belt-and-suspenders so
    even if a future model emits done(pass) without clicking, the
    orchestrator rejects it.
    """
    provider = os.getenv("AGENT_PROVIDER", "openai").lower().strip()
    if provider in ("openai", "platform"):
        # REQ-447: full STEP_PROMPT for OpenAI — yesterday's demo 1-59
        # green baseline. Untouched by REQ-436's per-step trimming.
        # REQ-541: `platform` (Claude Opus via ColdVault Platform) also gets
        # the FULL prompt — VARIABLE ISOLATION: the only variable changing vs
        # the GPT-5.4 baseline must be the model. The REQ-436 per-step "diet"
        # exists to unblock weak open-weights models (Qwen), not frontier ones.
        return STEP_PROMPT.format(
            step_text=step_text or "",
            history=history_text or "Nothing yet — this is the first step.",
            image_width=image_width, image_height=image_height,
        )
    # Non-OpenAI providers: per-step-type minimal prompt (REQ-436).
    if not step_text:
        return STEP_PROMPT.format(
            step_text="", history=history_text or "",
            image_width=image_width, image_height=image_height,
        )
    leading = re.sub(r"^[\d\W]+", "", step_text.strip().lower()).strip()
    verb = leading.split(None, 1)[0] if leading else ""
    template = _STEP_PROMPT_BY_VERB.get(verb)
    if template is None:
        # Unknown verb — use the full STEP_PROMPT, history block from caller.
        return STEP_PROMPT.format(
            step_text=step_text,
            history=history_text or "Nothing relevant.",
            image_width=image_width, image_height=image_height,
        )
    return template.format(
        step_text=step_text, image_width=image_width, image_height=image_height,
    )


def _tools_for_step(step_text):
    """Return the subset of TOOLS appropriate for a step's leading verb.

    REQ-448: mirror REQ-447's per-provider pattern.
    OpenAI — and, per REQ-541, the `platform` provider (Claude Opus via
    ColdVault Platform) — get the FULL tool array because the full STEP_PROMPT
    teaches every tool; restricting tools below what the prompt teaches creates
    cognitive dissonance (model tries to call a tool that's not in the
    schema). Weak open-weights models (dashscope/redpill) get the per-verb
    subset because their minimal STEP_PROMPT matches that subset. (REQ-528:
    the legacy DOM-focus tool was removed from the toolset entirely —
    vision-only architecture.)

    Always includes done + stuck so the agent can exit. Unknown leading
    verbs always get the full toolbox.
    """
    provider = os.getenv("AGENT_PROVIDER", "openai").lower().strip()
    if provider in ("openai", "platform"):
        # REQ-448: OpenAI sees the full STEP_PROMPT (REQ-447); must see
        # full TOOLS array to avoid prompt-vs-schema mismatch.
        # REQ-541: `platform` (Opus via Platform) gets the full TOOLS array
        # for the same reason — full prompt is paired with the full toolset.
        return TOOLS
    if not step_text:
        return TOOLS
    # First whitespace-separated word, lowercased, stripped of punctuation/numbers.
    leading = step_text.strip().lower()
    # Skip a leading "1. " / "2) " etc.
    leading = re.sub(r"^[\d\W]+", "", leading).strip()
    verb = leading.split(None, 1)[0] if leading else ""
    profile = _STEP_TOOL_PROFILES.get(verb)
    if profile is None:
        return TOOLS
    allowed = set(profile) | {"done", "stuck"}
    return [t for t in TOOLS if t["function"]["name"] in allowed]


# REQ-034: merge_click_type_pairs / _is_click_on_input / _is_type_step are
# imported from backend.step_patterns (single source of truth, shared with
# compiler.py).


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
    # REQ-420: track the live marker-visible screenshot from the most recent
    # REQ-052 confirmation loop. _record_step uses it as evidence so the
    # dashboard's "Marker" thumbnail shows where the AI was targeting on
    # every coord-action step, not just on confirmation_unverified failure.
    # Cleared at the start of each step so stale markers don't leak across.
    last_marker_b64 = None
    iteration = 0  # global iteration counter for CDP step numbers

    await ws_send({"type": "start_run", "run_id": run.run_id})

    try:
        # Single-step injection: feed agent ONE step at a time
        # REQ-452: per-step attempt count bumped 5 → 10. Rating clicks
        # (Demo step 11 "3 on 1-5 scale") and small targets occasionally
        # exhaust 5 attempts on REQ-052 confirmation_unverified before the
        # model finds an acceptable position. Yesterday's GPT-5.4 1-59 run
        # was within 5 by luck; today's run hit it at step 11. 10 gives
        # more headroom for tight visual targets without unbounded loops.
        for step_idx, step_text in enumerate(step_texts):
            if run.abort_requested:
                _pad_remaining_steps(
                    run, StepStatus.FAILED, on_step_complete, last_screenshot_b64,
                    verification_method="aborted_by_user",
                )
                run.status = RunStatus.ABORTED
                run.status_message = "Stopped by user"
                break

            run.current_step = step_idx + 1
            run.status_message = f"Step {step_idx + 1}/{len(step_texts)}: {step_text[:50]}"
            logger.info("=== STEP %d/%d: %s ===", step_idx + 1, len(step_texts), step_text[:60])

            # REQ-420: clear stale marker from previous step.
            last_marker_b64 = None

            # REQ-032: per-step action log — resets at each step start.
            step_actions = []
            grid_nv_count = 0  # REQ-542: consecutive grid NOT_VISIBLE this step
            # REQ-554: per-step view accumulation — key (scroll_y, scroll_x) -> _ActTile. Grows
            # as the model moves the view in ANY direction; NO view is overwritten or lost; ALL
            # are shown each ACT turn so the model can correlate a target's row and column header
            # across views. RESET here (per step) — nothing accumulates across steps.
            act_tiles: dict[tuple[int, int], _ActTile] = {}
            act_anchor: tuple | None = None             # (img_h, img_w) of the chronological 1st view

            # Agent gets max 5 iterations per step (tool calls to complete one step)
            step_done = False
            for attempt in range(_STEP_MAX_CYCLES):  # REQ-553: nav budget (scroll/wait skip VERIFY)
                if run.abort_requested:
                    _pad_remaining_steps(
                        run, StepStatus.FAILED, on_step_complete, last_screenshot_b64,
                        verification_method="aborted_by_user",
                    )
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
                                 StepStatus.FAILED, on_step_complete,
                                 verification_method="screenshot_timeout")
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = "Screenshot timeout"
                    step_done = True
                    break

                # REQ-057: extension sends screenshot=None on no_active_tab
                # (per extension/background.js REQ-038 path). dict.get default
                # only triggers when key is MISSING, not when value is None,
                # so guard with `or ""` to coerce None -> empty string.
                # Without this, `"," in None` raised TypeError mid-run.
                screenshot_b64 = ss_data.get("screenshot") or ""
                viewport = ss_data.get("viewport", {}) or {}
                viewport_width = viewport.get("width", 1024)
                viewport_height = viewport.get("height", 768)
                # REQ-466: surface devicePixelRatio so
                # _check_coord_space_anomaly can log it accurately on
                # Retina environments instead of "unknown".
                viewport_dpr = viewport.get("devicePixelRatio")
                if not screenshot_b64:
                    logger.warning(
                        "Step %d: no screenshot returned by extension "
                        "(no_active_tab or capture failure) — aborting step",
                        step_idx + 1)
                    _record_step(run, step_idx, "no_screenshot", {},
                                 StepStatus.FAILED, on_step_complete,
                                 None, None,
                                 verification_method="screenshot_timeout")
                    _pad_remaining_steps(run, StepStatus.FAILED,
                                         on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = (
                        f"Step {step_idx + 1}: extension did not return a screenshot "
                        f"(active tab likely gone)")
                    step_done = True
                    break
                if "," in screenshot_b64:
                    screenshot_b64 = screenshot_b64.split(",", 1)[1]
                last_screenshot_b64 = screenshot_b64

                # REQ-048: read ACTUAL image dimensions from the PNG bytes so
                # the prompt and the model agree on the coordinate space.
                # Fall back to viewport dims if the PNG header parse fails
                # (corrupt screenshot — rare, logged).
                try:
                    img_bytes = base64.b64decode(screenshot_b64)
                    image_width, image_height = _png_dimensions(img_bytes)
                except Exception as exc:
                    logger.warning("REQ-048 PNG dim parse failed; falling back to viewport: %s", exc)
                    image_width, image_height = viewport_width, viewport_height

                # REQ-554: add this view to the per-step mosaic (keep all, collapse near-dups,
                # anchor the shared grid scale to the chronological 1st view). No eviction —
                # act_tiles is naturally bounded by the loop budget.
                try:
                    act_anchor = _accumulate_act_tile(
                        act_tiles, act_anchor, ss_data, screenshot_b64,
                        image_width, image_height, _ACT_DEDUP_EPS)
                except ValueError as exc:
                    # criterion 6: a genuinely-missing scrollY anchors nothing — FAIL LOUD, but
                    # abort the step cleanly with a clear reason (not a silent 0 mis-anchor, and
                    # not an uncaught crash of the whole run).
                    logger.error("Step %d: %s", step_idx + 1, exc)
                    _record_step(run, step_idx, "no_scrollY", {}, StepStatus.FAILED,
                                 on_step_complete, last_screenshot_b64,
                                 verification_method="capture_invalid")  # Not a timeout
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"Step {step_idx + 1}: {exc}"
                    step_done = True
                    break

                # 2. Build prompt for THIS step only — REQ-447 per-provider
                # selection: AGENT_PROVIDER=openai gets full STEP_PROMPT
                # (yesterday's known-good baseline), open models get the
                # REQ-436 per-step-type minimal prompt. _step_prompt_for
                # handles the switch + the history block.
                safe_step = step_text.replace("{", "{{").replace("}", "}}")
                # REQ-554 ACT phase: the model judges the per-step MOSAIC — ALL views accumulated
                # so far this step, each gridded on ONE shared continuous grid (row AND column
                # labels anchored to absolute scroll position), sorted top→bottom / left→right.
                # So the model holds every view it has explored (e.g. a column header in one tile
                # and the target row in another) in a SINGLE call and can correlate them.
                # Verification is a SEPARATE call (no action tools).
                system = ACT_PROMPT.format(step_text=safe_step)
                messages = [
                    {"role": "system", "content": system},
                    {"role": "user", "content": _act_user_content(act_tiles, safe_step, act_anchor)},
                ]
                step_tools = ACT_TOOLS
                if len(act_tiles) > 2:                       # Telemetry on heavy mosaics
                    logger.info("Step %d: ACT mosaic = %d accumulated views (token-heavy)",
                                step_idx + 1, len(act_tiles))

                # 3. Call AI — REQ-434 routes through provider dispatch.
                # Provider/model picked by AGENT_PROVIDER + AGENT_MODEL env
                # vars; default openai/gpt-5.4 keeps existing prod behaviour.
                try:
                    def _call_ai():
                        r = _provider_call_chat(
                            "agent",
                            messages,
                            tools=step_tools,
                            max_completion_tokens=500,
                            timeout=60,
                        )
                        if r.status_code != 200:
                            logger.error("agent provider error %d: %s",
                                         r.status_code, r.text[:500])
                        r.raise_for_status()
                        return r.json()
                    data = await asyncio.to_thread(_call_ai)
                except Exception as exc:
                    logger.error("Step %d AI call failed: %s", step_idx + 1, exc)
                    _record_step(run, step_idx, "ai_error", {"error": str(exc)},
                                 StepStatus.FAILED, on_step_complete, screenshot_b64,
                                 verification_method="ai_error")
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
                    # REQ-437: log the full reasoning content (up to 500 chars)
                    # when no tool_call is returned. Open-model failure mode
                    # observed 2026-05-25: Qwen-VL emits free-text reasoning
                    # on step 3 (matrix click) instead of calling click().
                    # Truncated to 60 chars previously, which hid the cause.
                    logger.info(
                        "Step %d attempt %d: NO_TOOL_CALL — content=%r",
                        step_idx + 1, attempt + 1, (reasoning or "")[:500],
                    )
                    continue

                tool = tool_calls[0]
                func = tool.get("function", {})
                tool_name = func.get("name", "unknown")
                raw_args = func.get("arguments", "")
                # REQ-439: tolerant parser handles Qwen-VL's bracket-bug
                # quirks (trailing `]}` → `}`) before declaring the args
                # malformed. Strict json.loads is tried first inside the
                # helper so OpenAI/GPT-5.4 path is unchanged.
                if raw_args:
                    tool_args = _parse_tool_args_tolerant(raw_args)
                else:
                    tool_args = {}
                if tool_args is None:
                    # REQ-437: log raw_args (up to 500 chars) so we can
                    # see exactly what didn't parse even after REQ-439
                    # repairs. REQ-439 logs the SUCCESSFUL repairs at INFO;
                    # this WARN fires only for truly unparseable inputs.
                    logger.warning(
                        "Step %d attempt %d: BAD_TOOL_ARGS tool=%s "
                        "raw_args=%r (unrepairable)",
                        step_idx + 1, attempt + 1, tool_name,
                        (raw_args or "")[:500],
                    )
                    continue

                logger.info("Step %d attempt %d: %s(%s)",
                            step_idx + 1, attempt + 1, tool_name, json.dumps(tool_args)[:60])
                # REQ-544 telemetry: log the model's reasoning on EVERY attempt
                # (not just NO_TOOL_CALL), so we can see WHY it chose this tool —
                # e.g. why it scrolls/verifies instead of done(pass) after a
                # modal it clicked has closed. Truncated to 600 chars.
                if reasoning:
                    logger.info("Step %d attempt %d REASONING: %s",
                                step_idx + 1, attempt + 1, reasoning[:600])

                # 5. REQ-551: handle `stuck` — the only step-ending tool the ACT phase
                # has (`done` is now the separate VERIFY phase).
                if tool_name == "stuck":
                    _record_step(run, step_idx, step_text[:40], tool_args,
                                 StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning,
                                 verification_method="agent_stuck",
                                 marker_screenshot_b64=last_marker_b64)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"Stuck at step {step_idx + 1}: {tool_args.get('reason', '')}"
                    step_done = True
                    break

                # 6. Execute action tool
                # REQ-048: the agent emits coordinates in SCREENSHOT-pixel space
                # (what it sees in the image). Pass the image/viewport ratio to
                # _execute_tool so click_at/type_text scale to CSS-pixel space
                # before CDP dispatch. This is the deterministic protocol adapter
                # — vision happens in AI, arithmetic happens in code.
                #
                # REQ-052: for click/type_text with non-zero coords, run the
                # pre-click confirmation loop first. Marker is shown on the
                # page; the AI is asked to confirm or adjust before the actual
                # CDP click is dispatched. On exhausted-unconfirmed, record the
                # step FAILED with verification_method=confirmation_unverified
                # and skip _execute_tool entirely (we do NOT click unsure).
                if tool_name in ("click", "type_text") and isinstance(tool_args, dict):
                    # REQ-440: Qwen2.5-VL-32B occasionally emits coords as a
                    # single-element list — `"x": [753]` instead of `"x": 753`.
                    # _confirm_click_position calls `int(ai_x)` and crashes
                    # with "int() argument must be ... not 'list'". Defensive
                    # coercion: if the value is a list/tuple, take the first
                    # element. OpenAI / GPT-5.4 always emits scalars so the
                    # default path is unchanged.
                    proposed_x = _coerce_coord(tool_args.get("x", 0))
                    proposed_y = _coerce_coord(tool_args.get("y", 0))
                    # Skip confirmation ONLY for the type_text(0,0) sentinel —
                    # REQ-033's "no coord, focus only" mode where the (0,0)
                    # value is explicitly a marker meaning "type at current
                    # focus, no positional argument."
                    #
                    # A literal click at (0,0) on a real page IS a valid
                    # coordinate (top-left of viewport) and MUST be confirmed.
                    # the previous check
                    # `not (proposed_x == 0 and proposed_y == 0)` wrongly
                    # skipped click(0,0) too — fixed by gating on tool_name.
                    is_type_text_sentinel = (
                        tool_name == "type_text"
                        and proposed_x == 0
                        and proposed_y == 0
                    )
                    needs_confirm = not is_type_text_sentinel
                else:
                    needs_confirm = False
                # REQ-544: track a successful grid-resolved click so we can give
                # the agent CONFIDENT feedback (it landed; the next screenshot is
                # fresh) — the telemetry showed it doubts "my click missed / the
                # screenshot is stale" and wanders instead of done(pass).
                grid_clicked = False
                grid_click_xy = None
                # Dead code: the `if needs_confirm:`
                # block below must sit at the SAME indentation as the
                # `if/else needs_confirm` above — NOT inside the `else:`
                # branch where it would be unreachable. This is the
                # confirmation entry point for click + type_text-with-coords.
                # REQ-545: generic continuous-grid grounder for the routed cases
                # (type_text + matrix/off-screen clicks). Checked BEFORE the grid
                # path so a matrix click takes the mosaic route, not REQ-542.
                used_generic = needs_confirm and _use_generic_grounding(tool_name)
                if used_generic:
                    # pass the FULL step text (no [:80]) — the mosaic
                    # grounder relies on the complete column/header semantics, and
                    # truncation violates the No-Premature-Optimization rule.
                    generic_target = (tool_args.get("target")
                                      or tool_args.get("description")
                                      or tool_args.get("text")
                                      or step_text)
                    _gstep = [0]

                    def _gnext():
                        _gstep[0] += 1
                        return (step_idx + 1) * 10000 + _gstep[0]

                    async def _gcap():
                        # REQ-547/549: delegate to the module-level, unit-tested
                        # _generic_capture (waits for "screenshot_result" + the
                        # sub-step id; bounded retry; fail loud). Returns
                        # (png, scrollY) — the grounder keys tiles by scrollY.
                        return await _generic_capture(
                            ws_send, ws_receive_queue, _gnext, run,
                            label=f"step {step_idx + 1}")

                    async def _gscroll(direction):
                        # REQ-547: delegate to the module-level, unit-tested
                        # _generic_scroll (awaits "scroll_result" + sub-step id).
                        return await _generic_scroll(
                            ws_send, ws_receive_queue, _gnext, direction, run)

                    def _gcall_sync(msgs):
                        # raise on failure instead of returning "" — a
                        # swallowed error is indistinguishable from a model parse
                        # failure in the trace. The exception propagates to the
                        # ground_target try/except below (logged + step fails).
                        # Log STATUS ONLY (no response body) to avoid info disclosure.
                        r = _provider_call_chat("agent", msgs,
                                                max_completion_tokens=256, timeout=60)
                        if r.status_code != 200:
                            logger.error("REQ-545 generic model HTTP %d", r.status_code)
                            raise RuntimeError(f"generic grounding model HTTP {r.status_code}")
                        return (r.json().get("choices", [{}])[0]
                                .get("message", {}).get("content", "") or "")

                    async def _gcall(msgs):
                        # bound the worker thread so a hung HTTP/thread
                        # can't stall the step. Inner _provider_call_chat timeout
                        # is 60s; cap a bit above. TimeoutError -> ground_target
                        # try/except -> step fails loud.
                        return await asyncio.wait_for(
                            asyncio.to_thread(_gcall_sync, msgs), timeout=90)

                    # REQ-549 mechanic 8 (NEVER pixels): the REQ-542 pixel-refine
                    # hand-off (`_grefine`/locate_click_target) is GONE. Precision now
                    # comes from the Level-2 grid ZOOM inside ground_target, which uses
                    # the same `_gcall` model — no separate pixel grounder.
                    #
                    # REQ-555: if the agent NAMED the target's CELL on its accumulated mosaic
                    # grid (column letter + global row), ground AT that cell — the agent already
                    # navigated + correlated the row and column header across views (REQ-554), so
                    # grounding only REFINES (a Level-2 zoom at the located cell) and never re-
                    # explores/re-derives the row. That re-derivation is exactly the step-9 bug
                    # (the grounder scrolled back to the headers and grounded the header's own
                    # cell, not the target row). The cell maps to a document position on the SAME
                    # SHARED grid the mosaic used: cell_h/cell_w from the chronological anchor view
                    # (REQ-554 math). A click WITHOUT a cell (a simple, single-view target) keeps
                    # the legacy ground_target navigation (criterion 6).
                    _g555 = _req555_locate(tool_args, act_anchor)
                    _cell_arg = (tool_args.get("cell")
                                 if isinstance(tool_args, dict) else None)
                    if _cell_arg and _g555 is None:
                        # REQ-555 (2026-06-06): the agent TRIED to name a matrix cell but it
                        # is unusable (unparseable / out of range). Do NOT fall back to
                        # ground_target — its re-exploration can re-ground the column header
                        # instead of the row (the exact step-9 bug REQ-555 fixes). Re-ask the ACT
                        # model ONCE for a valid cell; if it
                        # is STILL unusable, FAIL LOUD (criterion 5: no silent wrong-cell click).
                        logger.warning("REQ-555 step %d: agent cell=%r unusable — re-asking once",
                                       step_idx + 1, _cell_arg)
                        _g555 = await _reask_act_cell(messages, step_tools, _cell_arg,
                                                      act_anchor, f"step {step_idx + 1}")
                        if _g555 is None:
                            logger.info("REQ-555 step %d: cell still unusable after re-ask "
                                        "-> fail loud", step_idx + 1)
                            _record_step(
                                run, step_idx, step_text[:40], tool_args,
                                StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning,
                                verification_method="grid_unverified",
                                marker_screenshot_b64=last_marker_b64)
                            _pad_remaining_steps(run, StepStatus.FAILED,
                                                 on_step_complete, last_screenshot_b64)
                            run.status = RunStatus.ABORTED
                            run.status_message = (
                                f"Step {step_idx + 1}: REQ-555 agent named an invalid grid cell "
                                f"({_cell_arg!r}) and the re-ask did not yield a valid one")
                            step_done = True
                            break
                    try:
                        if _g555 is not None:
                            _g555_col, _g555_row, _g555_cw, _g555_ch = _g555
                            logger.info("REQ-555 step %d ground AT agent-located cell "
                                        "col=%d row=%d (cell_wh=%.1f,%.1f) — no re-exploration",
                                        step_idx + 1, _g555_col, _g555_row, _g555_cw, _g555_ch)
                            gclick = await ground_at_cell(
                                _gcap, _gscroll, _gcall, generic_target,
                                _g555_col, _g555_row, _g555_cw, _g555_ch)
                        else:
                            gclick = await ground_target(_gcap, _gscroll, _gcall, generic_target)
                    except asyncio.CancelledError:
                        raise
                    except asyncio.TimeoutError:
                        # surface a distinct timeout (model/thread hang via
                        # the _gcall wait_for) rather than a generic error.
                        logger.warning("REQ-545 step %d generic grounding TIMED OUT",
                                       step_idx + 1)
                        gclick = GroundedClick(fail="generic grounding timed out")
                    except Exception as exc:
                        logger.exception("REQ-545 step %d generic grounding raised: %s",
                                         step_idx + 1, exc)
                        gclick = None
                    logger.info("REQ-545 step %d generic trace=%s",
                                step_idx + 1, getattr(gclick, "trace", None))

                    if gclick is None or not gclick.ok:
                        reason = (getattr(gclick, "fail", None)
                                  or (f"target not found on page ({gclick.abstain})"
                                      if gclick and gclick.abstain else "generic grounding error"))
                        logger.info("REQ-545 step %d generic FAIL: %s", step_idx + 1, reason)
                        _record_step(
                            run, step_idx, step_text[:40], tool_args,
                            StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning,
                            verification_method="grid_unverified",
                            marker_screenshot_b64=last_marker_b64)
                        _pad_remaining_steps(run, StepStatus.FAILED,
                                             on_step_complete, last_screenshot_b64)
                        run.status = RunStatus.ABORTED
                        run.status_message = (
                            f"Step {step_idx + 1}: REQ-545 generic grounding failed: {reason}")
                        step_done = True
                        break

                    # Success — the pixel is in the FRESH repositioned frame; make
                    # that frame the basis for _to_css + marker + evidence (the
                    # page is currently AT that scroll position, so the CDP click
                    # dispatches at the right place). Rebase the image dims to the
                    # fresh frame; viewport_width/height are scroll-INVARIANT (the
                    # window CSS size doesn't change when you scroll), so the outer
                    # viewport values stay correct for _to_css.
                    screenshot_b64 = base64.b64encode(gclick.frame_png).decode()
                    image_width, image_height = Image.open(BytesIO(gclick.frame_png)).size
                    tool_args["x"], tool_args["y"] = gclick.pixel
                    grid_clicked = True            # REQ-544: confident-feedback flag
                    grid_click_xy = gclick.pixel
                    logger.info("REQ-545 COORD_TRACE step=%d generic pixel=(%d,%d) calls=%d",
                                step_idx + 1, gclick.pixel[0], gclick.pixel[1], gclick.calls)
                    try:
                        last_marker_b64 = base64.b64encode(_overlay_target_dot(
                            gclick.frame_png, gclick.pixel[0], gclick.pixel[1])).decode()
                    except Exception:
                        last_marker_b64 = None
                    # REQ-544 Phase 2 left the grid path EVIDENCE-ONLY (no live marker) because a
                    # hide that couldn't resolve a generationId PERSISTED into the next screenshot
                    # and the agent read the stale reticle as pre-click and wandered. REQ-557
                    # RE-ENABLES the live marker — but safely: the marker is sent in _execute_tool
                    # for EVERY click (so a human watching sees where it lands), and content.js
                    # UNCONDITIONALLY clears any marker at the start of every take_screenshot, so the
                    # model's screenshots are guaranteed marker-free regardless of any hide race —
                    # the REQ-544 failure mode cannot recur. `last_marker_b64` (_overlay_target_dot)
                    # still annotates the saved report image for the evidence trail.

                    if tool_name == "type_text":
                        # REQ-548 #5: focus-verify before typing. Click the
                        # grounded focus pixel, screenshot, confirm a field is
                        # focused, THEN type at the focused field (sentinel 0,0 =
                        # type at current focus, no re-click). Fail loud if focus
                        # can't be confirmed — never blind-type into the wrong place.
                        _focus_ok = None
                        try:
                            fcx, fcy = _to_css(gclick.pixel[0], gclick.pixel[1],
                                               image_width, image_height,
                                               viewport_width, viewport_height)
                            _click_sub = _gnext()
                            await ws_send({"type": "click_at", "step": _click_sub,
                                           "x": fcx, "y": fcy})
                            # AWAIT the click's action_result (not a bare
                            # sleep) so focus has actually changed before we
                            # screenshot — same pattern as the main click path.
                            await _wait_for_message("action_result", _click_sub,
                                                    ws_receive_queue, timeout=10, run=run)
                            await asyncio.sleep(0.3)   # brief settle for caret/highlight render
                            _fframe, _ = await _gcap()   # REQ-549: _gcap now returns (png, scrollY)
                            _focus_ok = _parse_focus(
                                await _gcall(_focus_check_messages(_fframe, generic_target)))
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.warning("REQ-545 step %d focus-verify error: %s",
                                           step_idx + 1, exc)
                            _focus_ok = None
                        if not _focus_ok:
                            logger.info("REQ-545 step %d focus NOT verified -> fail loud",
                                        step_idx + 1)
                            _record_step(
                                run, step_idx, step_text[:40], tool_args,
                                StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning,
                                verification_method="grid_unverified",
                                marker_screenshot_b64=last_marker_b64)
                            _pad_remaining_steps(run, StepStatus.FAILED,
                                                 on_step_complete, last_screenshot_b64)
                            run.status = RunStatus.ABORTED
                            run.status_message = (
                                f"Step {step_idx + 1}: type_text focus not verified")
                            step_done = True
                            break
                        # Focus confirmed — type at the current focus (no re-click).
                        tool_args["x"], tool_args["y"] = 0, 0

                if needs_confirm and not used_generic and _use_grid_grounding(tool_name):
                    # REQ-542: grid-select coarse->fine grounding REPLACES the
                    # REQ-052 free-coordinate confirm loop for CLICKS (type_text
                    # stays on the legacy loop below). The model selects a cell;
                    # locate_click_target returns a pixel in ORIGINAL screenshot
                    # space (same space _to_css expects — no double-scaling).
                    grid_target = (tool_args.get("target")
                                   or tool_args.get("description")
                                   or step_text[:80])

                    def _grid_call(msgs):
                        try:
                            # 256 (not 64): a reasoning model may spend tokens
                            # before emitting the short cell label.
                            r = _provider_call_chat("agent", msgs,
                                                    max_completion_tokens=256, timeout=60)
                            if r.status_code != 200:
                                logger.error("REQ-542 grid HTTP %d: %s",
                                             r.status_code, r.text[:300])
                                return ""
                            return (r.json().get("choices", [{}])[0]
                                    .get("message", {}).get("content", "") or "")
                        except Exception as exc:
                            logger.warning("REQ-542 grid call failed: %s", exc)
                            return ""
                    try:
                        gres = await asyncio.to_thread(
                            locate_click_target, base64.b64decode(screenshot_b64),
                            grid_target, _grid_call)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.exception("REQ-542 step %d: grid grounding raised: %s",
                                         step_idx + 1, exc)
                        gres = None
                    logger.info("REQ-542 step %d grid trace=%s",
                                step_idx + 1, getattr(gres, "trace", None))
                    _decision = _grid_decision(gres)
                    if _decision == "scroll":
                        # Target not on screen — hint a scroll then retry, but cap the
                        # re-scroll attempts so a persistently-invisible target fails
                        # fast instead of amplifying calls.
                        grid_nv_count += 1
                        if grid_nv_count >= GRID_NOT_VISIBLE_MAX:
                            logger.info("REQ-542 step %d: NOT_VISIBLE x%d — failing step",
                                        step_idx + 1, grid_nv_count)
                            _record_step(
                                run, step_idx, step_text[:40], tool_args,
                                StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning,
                                verification_method="grid_unverified",
                                marker_screenshot_b64=last_marker_b64)
                            _pad_remaining_steps(run, StepStatus.FAILED,
                                                 on_step_complete, last_screenshot_b64)
                            run.status = RunStatus.ABORTED
                            run.status_message = (
                                f"Step {step_idx + 1}: target not visible after "
                                f"{grid_nv_count} scroll attempts")
                            step_done = True
                            break
                        step_actions.append(("click", tool_args,
                            "TARGET_NOT_VISIBLE — not in the current screenshot. "
                            "Call scroll() to bring it into view, then try again."))
                        continue
                    if _decision == "fail":
                        reason = getattr(gres, "fail", None) or "grid grounding error"
                        logger.info("REQ-542 step %d grid FAIL: %s", step_idx + 1, reason)
                        _record_step(
                            run, step_idx, step_text[:40], tool_args,
                            StepStatus.FAILED, on_step_complete, screenshot_b64, reasoning,
                            verification_method="grid_unverified",
                            marker_screenshot_b64=last_marker_b64)
                        _pad_remaining_steps(run, StepStatus.FAILED,
                                             on_step_complete, last_screenshot_b64)
                        run.status = RunStatus.ABORTED
                        run.status_message = (
                            f"Step {step_idx + 1}: REQ-542 grid grounding failed: {reason}")
                        step_done = True
                        break
                    # Success — write the resolved ORIGINAL-space pixel; the
                    # unchanged image_width/height feed _to_css for the DPR
                    # transform (REQ-542 invariant 3: no double-scaling).
                    tool_args["x"], tool_args["y"] = gres.pixel
                    grid_clicked = True            # REQ-544: confident-feedback flag
                    grid_click_xy = gres.pixel
                    logger.info("REQ-542 COORD_TRACE step=%d grid pixel=(%d,%d) calls=%d",
                                step_idx + 1, gres.pixel[0], gres.pixel[1], gres.calls)
                    try:
                        last_marker_b64 = base64.b64encode(_overlay_target_dot(
                            base64.b64decode(screenshot_b64),
                            gres.pixel[0], gres.pixel[1])).decode()
                    except Exception:
                        last_marker_b64 = None
                    # REQ-542: show the on-page marker at the resolved click point
                    # so the user can SEE where it lands (grid grounding bypassed
                    # the REQ-052 live marker). Visibility only — the click is
                    # already resolved; we show briefly then hide BEFORE the CDP
                    # click (matching REQ-052's safe sequence). Non-fatal on error.
                    _marker_shown = False
                    _marker_gen = None
                    try:
                        mcx, mcy = _to_css(gres.pixel[0], gres.pixel[1],
                                           image_width, image_height,
                                           viewport_width, viewport_height)
                        await ws_send(_build_show_marker_msg(
                            step_idx + 1, mcx, mcy, "GRID", 0))
                        _marker_shown = True
                        mres = await _wait_for_message(
                            "marker_result", step_idx + 1, ws_receive_queue,
                            timeout=3, run=run)
                        if isinstance(mres, dict):
                            _marker_gen = mres.get("generationId")
                        await asyncio.sleep(0.6)  # leave the pointer visible briefly
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning(
                            "REQ-542 step %d show-marker (visibility) failed, non-fatal: %s",
                            step_idx + 1, exc)
                    finally:
                        # guarantee teardown even on timeout/error so the
                        # marker never sticks on the user's screen.
                        if _marker_shown:
                            try:
                                await ws_send(_build_hide_marker_msg(step_idx + 1, _marker_gen))
                            except Exception:
                                pass

                if needs_confirm and not used_generic and not _use_grid_grounding(tool_name):
                    target_desc = (tool_args.get("description")
                                   or tool_args.get("text")
                                   or step_text[:60])
                    # wrap the helper call in
                    # try/except so a WebSocket disconnect or OpenAI
                    # crash inside the confirmation loop becomes a
                    # graceful step-fail instead of a run-ending
                    # unhandled exception.
                    try:
                        cr = await _confirm_click_position(
                            proposed_x, proposed_y, target_desc, step_text,
                            image_width, image_height, viewport_width, viewport_height,
                            ws_send, ws_receive_queue, run, iteration,
                            viewport_dpr=viewport_dpr,
                        )
                    except asyncio.CancelledError:
                        # NEVER swallow task cancellation.
                        # Re-raise so the orchestrator can propagate the stop
                        # cleanly through the agent loop.
                        raise
                    except Exception as exc:
                        # use logger.exception so the
                        # full traceback (TypeError, JSONDecodeError, etc.)
                        # is captured in production logs instead of just the
                        # str(exc) summary.
                        logger.exception(
                            "REQ-052 step %d attempt %d: confirm helper raised: %s",
                            step_idx + 1, attempt + 1, exc)
                        cr = {"confirmed": False, "x": proposed_x, "y": proposed_y,
                              "image_width": image_width, "image_height": image_height,
                              "viewport_width": viewport_width,
                              "viewport_height": viewport_height,
                              "last_screenshot_b64": None}
                    if not cr["confirmed"]:
                        logger.info(
                            "REQ-052 step %d attempt %d: confirmation_unverified (last (%d,%d))",
                            step_idx + 1, attempt + 1, cr["x"], cr["y"])
                        # record with the FRESH
                        # marker-visible screenshot from the confirmation
                        # loop so failure evidence shows WHY the AI
                        # rejected the position. REQ-420: also pass the
                        # marker-visible screenshot under its own field
                        # so the dashboard's "Marker" thumbnail renders.
                        marker_b64 = cr.get("last_screenshot_b64")
                        # Pre-loop screenshot is the cleanest "before" state.
                        # If no marker capture happened, fall back to using
                        # the pre-loop screenshot for both.
                        evidence_b64 = screenshot_b64
                        _record_step(
                            run, step_idx, step_text[:40], tool_args,
                            StepStatus.FAILED, on_step_complete,
                            evidence_b64, reasoning,
                            extra={"x": cr["x"], "y": cr["y"]},
                            verification_method="confirmation_unverified",
                            marker_screenshot_b64=marker_b64,
                        )
                        _pad_remaining_steps(run, StepStatus.FAILED,
                                             on_step_complete, last_screenshot_b64)
                        run.status = RunStatus.ABORTED
                        run.status_message = (
                            f"Step {step_idx + 1}: REQ-052 confirmation exhausted; "
                            f"agent could not verify click position lands on target")
                        step_done = True
                        break
                    # Confirmation succeeded — write back the confirmed
                    # coords AND propagate possibly-updated image/viewport
                    # dims to _execute_tool so the final CDP translation
                    # uses the latest values
                    # (stale viewport math).
                    tool_args["x"] = cr["x"]
                    tool_args["y"] = cr["y"]
                    # REQ-420: capture the live marker-visible screenshot so
                    # the upcoming done(pass)/done(fail) _record_step call
                    # can persist it as evidence for the dashboard's Marker
                    # thumbnail. The marker is currently HIDDEN on the page
                    # (_confirm_click_position's try/finally), but the
                    # captured screenshot from the last confirmation round
                    # IS the one with the marker visible.
                    last_marker_b64 = cr.get("last_screenshot_b64")
                    image_width = cr["image_width"]
                    image_height = cr["image_height"]
                    viewport_width = cr["viewport_width"]
                    viewport_height = cr["viewport_height"]
                try:
                    tool_result = await _execute_tool(
                        tool_name, tool_args, ws_send, ws_receive_queue, run, iteration,
                        image_width=image_width, image_height=image_height,
                        viewport_width=viewport_width, viewport_height=viewport_height,
                        viewport_dpr=viewport_dpr,
                        # Previously passed iteration (global
                        # WS counter) as step_idx to _check_coord_space_anomaly,
                        # producing misleading log entries. Plumb the real
                        # step number from the enumerate loop.
                        plan_step_idx=step_idx)
                except Exception as exc:
                    logger.error("Step %d tool %s failed: %s", step_idx + 1, tool_name, exc)
                    tool_result = "failed"

                # REQ-032: record this attempt so the next attempt sees it.
                # REQ-544: for a grid-resolved click that dispatched, record a
                # CONFIDENT result (it landed; screenshot is fresh; vanished
                # target = success) instead of the bare "done" the agent distrusts.
                step_actions.append((tool_name, tool_args,
                                     _record_click_result(grid_clicked, grid_click_xy, tool_result)))

                # REQ-551: do NOT `continue` on a transport error. A click may
                # have ALREADY mutated the DOM even though its result timed out, and a blind
                # re-ACT (same screenshot, no new frame) would re-click = a double-click,
                # defeating the whole invariant. ALWAYS fall through to VERIFY, which judges
                # the ACTUAL end-state — and the mutating-no-retry policy fails safely if the
                # action truly did not dispatch (VERIFY sees no change → mutating → fail).
                if tool_result in ("timeout", "failed"):
                    logger.warning("Step %d cycle %d: %s transport result=%s — verifying actual state",
                                   step_idx + 1, attempt + 1, tool_name, tool_result)

                # REQ-553: a pure-navigation action (scroll/wait) only REPOSITIONS the view —
                # it can never complete or fail a click/type step. SKIP the VERIFY phase and
                # loop straight back to ACT (the next ACT acts on the now-revealed target).
                # This removes the unreliable VERIFY-after-scroll (prod step-9: done_fail on a
                # scroll-to-reveal aborted the step) and restores the pre-two-phase flow. The
                # loop is bounded by _STEP_MAX_CYCLES so runaway scrolling still fails loud.
                if tool_name in _NAV_TOOLS:
                    # A transport timeout/failure on a nav tool is NOT force-failed
                    # here — a scroll/wait is idempotent, so we re-ACT (the next ACT sees the
                    # same/updated frame and proceeds), and the _STEP_MAX_CYCLES budget bounds a
                    # persistently-broken extension to a loud max-attempts fail. Deliberate
                    # (keep-simple): no special transport-abort path for navigation.
                    logger.info("Step %d cycle %d: %s is navigation — skip VERIFY, re-ACT",
                                step_idx + 1, attempt + 1, tool_name)
                    continue

                # ── REQ-551 VERIFY phase ── a SEPARATE model call with NO action tools
                # (done_pass/done_fail/retry only) → the model PHYSICALLY cannot re-click
                # and toggle off its own correct action. Judges the FRESH END-STATE.
                _vc = [0]

                def _vnext():
                    _vc[0] += 1
                    return iteration * 1000 + _vc[0]

                verify_b64 = None
                try:
                    _vbytes, _ = await _generic_capture(
                        ws_send, ws_receive_queue, _vnext, run,
                        label=f"verify step {step_idx + 1}")
                    verify_b64 = base64.b64encode(_vbytes).decode()
                    last_screenshot_b64 = verify_b64
                except Exception as exc:
                    # Do NOT fall back to the STALE pre-action frame — VERIFY
                    # exists to judge the FRESH end-state. Leave it None; the policy below
                    # then force-fails a mutating action (never re-acts on a mutated state).
                    logger.warning("Step %d VERIFY capture failed: %s", step_idx + 1, exc)

                verdict, vsummary = "", ""
                if verify_b64 is not None:
                    vmessages = [
                        {"role": "system",
                         "content": VERIFY_PROMPT.format(step_text=safe_step, action=tool_name)},
                        {"role": "user", "content": [
                            {"type": "text", "text": f"Did this action satisfy the step? Step: {safe_step}"},
                            {"type": "image_url", "image_url": {
                                "url": f"data:image/png;base64,{verify_b64}", "detail": "high"}},
                        ]},
                    ]
                    def _call_verify():
                        # 500 (match ACT) — a reasoning model (Opus) can spend
                        # tokens thinking before the tool call; 300 risked truncating the
                        # verdict to empty → a spurious force-fail on the strict policy.
                        r = _provider_call_chat("agent", vmessages, tools=VERIFY_TOOLS,
                                                max_completion_tokens=500, timeout=60)
                        r.raise_for_status()
                        return r.json()
                    # re-calling VERIFY is NON-mutating (the action already
                    # happened), so retry the verify CALL on a transient API error instead
                    # of letting one 502 kill the run. We NEVER re-ACT — only re-verify.
                    # If all attempts fail, verdict stays "" → the policy force-fails a
                    # mutating action.
                    for _vatt in range(3):
                        try:
                            vdata = await asyncio.to_thread(_call_verify)
                            vchoice = vdata.get("choices", [{}])[0].get("message", {})
                            vcalls = vchoice.get("tool_calls", [])
                            verdict = (vcalls[0].get("function", {}).get("name", "") if vcalls else "")
                            vargs = (_parse_tool_args_tolerant(
                                vcalls[0].get("function", {}).get("arguments", "")) if vcalls else {}) or {}
                            vsummary = vargs.get("summary") or vargs.get("reason") or (vchoice.get("content") or "")
                            break
                        except Exception as exc:
                            logger.warning("Step %d VERIFY call attempt %d/3 failed: %s",
                                           step_idx + 1, _vatt + 1, exc)
                            vsummary = f"VERIFY call failed after retries: {exc}"
                            await asyncio.sleep(0.5)
                else:
                    vsummary = "VERIFY screenshot capture failed"
                logger.info("Step %d VERIFY -> %s: %s",
                            step_idx + 1, verdict or "(none)", str(vsummary)[:120])

                outcome = _verify_outcome(verdict, tool_name)   # pure policy
                # Evidence is the FRESH verify frame, or None if the capture
                # failed — do NOT poison the audit log with the stale pre-action frame.
                _evidence_b64 = verify_b64
                if outcome == "pass":
                    _record_step(run, step_idx, step_text[:40], tool_args,
                                 StepStatus.PASSED, on_step_complete, _evidence_b64, vsummary,
                                 verification_method="agent_done_pass",
                                 marker_screenshot_b64=last_marker_b64)
                    completed_history.append(f"Step {step_idx + 1}: {step_text} → PASS")
                    step_done = True
                    break
                if outcome == "fail":
                    _record_step(run, step_idx, step_text[:40], tool_args,
                                 StepStatus.FAILED, on_step_complete, _evidence_b64, vsummary,
                                 verification_method="agent_done_fail",
                                 marker_screenshot_b64=last_marker_b64)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, last_screenshot_b64)
                    run.status = RunStatus.ABORTED
                    run.status_message = (f"Step {step_idx + 1} not verified ({tool_name}): "
                                          f"{vsummary}")
                    step_done = True
                    break
                # outcome == "retry" — only a non-destructive scroll/wait reaches here.
                continue

            else:
                # Max attempts for this step — fail it
                if not step_done:
                    _record_step(run, step_idx, step_text[:40], {},
                                 StepStatus.FAILED, on_step_complete, last_screenshot_b64,
                                 verification_method="max_attempts",
                                 marker_screenshot_b64=last_marker_b64)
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


def _pad_remaining_steps(run, terminal_status, on_step_complete=None,
                         last_screenshot_b64=None, verification_method=None):
    """Pad run.results so every compiled step has a result for the dashboard.

    REQ-036: each padded step records a verification_method drawn from the
    closed enumeration. Default chosen from terminal_status:
    - PASSED → "padded_passed"
    - everything else → "padded_skipped"
    Caller may override (e.g., aborted_by_user) via verification_method.
    """
    pad_status = terminal_status if terminal_status == StepStatus.PASSED else StepStatus.SKIPPED
    pad_data_status = "done" if pad_status == StepStatus.PASSED else "skipped"
    if verification_method is None:
        verification_method = "padded_passed" if pad_status == StepStatus.PASSED else "padded_skipped"
    if verification_method not in VERIFICATION_METHODS:
        raise ValueError(
            f"Unknown verification_method {verification_method!r}; "
            f"must be one of {sorted(VERIFICATION_METHODS)}"
        )
    while len(run.results) < len(run.steps):
        idx = len(run.results)
        step_dict = run.steps[idx] if idx < len(run.steps) else {"step_number": idx + 1}
        pad = StepResult(step_number=idx + 1)
        pad.status = pad_status
        pad.started_at = time.time()
        pad.finished_at = time.time()
        pad.result_data = {"status": pad_data_status, "verification_method": verification_method}
        if last_screenshot_b64:
            pad.result_data["evidence"] = {
                "before_screenshot": f"data:image/png;base64,{last_screenshot_b64}",
            }
        run.results.append(pad)
        if on_step_complete:
            on_step_complete(step_dict, pad)


def _record_step(run, iteration, tool_name, tool_args, status,
                 on_step_complete, screenshot_b64=None, reasoning=None,
                 extra=None, verification_method=None,
                 marker_screenshot_b64=None):
    """Record a step result with full evidence.

    verification_method: one of VERIFICATION_METHODS (REQ-036). Recorded in
    result_data so ALCOA+ auditors can see HOW each step was verified.
    extra: optional dict merged into result_data (used for REQ-035's click
    coordinates and other audit fields). If extra also has
    verification_method, the explicit kwarg wins.
    marker_screenshot_b64: REQ-420 — the LIVE marker-visible screenshot
    captured by the REQ-052 confirmation loop (cr["last_screenshot_b64"]).
    When provided, takes priority over the REQ-049 synthetic red-dot
    overlay built from screenshot_b64. Either way, the result ends up in
    evidence["marker_screenshot"] for the dashboard's Marker thumbnail.
    """
    if verification_method is not None and verification_method not in VERIFICATION_METHODS:
        raise ValueError(
            f"Unknown verification_method {verification_method!r}; "
            f"must be one of {sorted(VERIFICATION_METHODS)}"
        )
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
        # REQ-420: prefer the LIVE marker-visible screenshot (from REQ-052
        # confirmation loop) over the synthetic red-dot overlay. The live
        # marker shows the actual rendered position on the actual page,
        # capturing any layout shifts that happened between the AI's
        # screenshot and the click. Fall back to REQ-049 synthetic overlay
        # when no live marker is available.
        if marker_screenshot_b64:
            step_result.result_data["evidence"]["marker_screenshot"] = (
                f"data:image/png;base64,{marker_screenshot_b64}"
            )
        elif tool_name in ("click", "type_text") and isinstance(tool_args, dict):
            # REQ-049: synthetic red-ring overlay at the AI's raw click
            # coords. Only for click/type_text steps with explicit x/y
            # (including 0, which is a valid pixel position even if rare
            # in real UIs). Other tools (wait, navigate, scroll, done,
            # stuck) have no meaningful click point to mark.
            # NOTE: uses `is not None` rather than truthiness so a literal
            # click at (0, 0) — top-left of the viewport — is still annotated.
            ax = tool_args.get("x")
            ay = tool_args.get("y")
            if ax is not None and ay is not None:
                try:
                    annotated = _overlay_target_dot(
                        base64.b64decode(screenshot_b64), ax, ay)
                    annotated_b64 = base64.b64encode(annotated).decode("ascii")
                    overlay_url = f"data:image/png;base64,{annotated_b64}"
                    # REQ-420: unified under marker_screenshot so the
                    # dashboard's single "Marker" cell renders for both
                    # live-marker and synthetic-overlay sources.
                    step_result.result_data["evidence"]["marker_screenshot"] = overlay_url
                    # Keep legacy key for any consumer that still reads it.
                    step_result.result_data["evidence"]["ai_target_screenshot"] = overlay_url
                except Exception as exc:
                    logger.warning("REQ-049 overlay skipped: %s", exc)
    if reasoning:
        step_result.result_data["reasoning"] = reasoning
    if extra:
        step_result.result_data.update(extra)
    # REQ-036: explicit kwarg always wins over extra so callers can't
    # accidentally drift from the closed enumeration.
    if verification_method is not None:
        step_result.result_data["verification_method"] = verification_method
    run.results.append(step_result)
    if on_step_complete:
        on_step_complete(step_dict, step_result)


def _to_css(x: int, y: int, image_width: int, image_height: int,
            viewport_width: int, viewport_height: int) -> tuple[int, int]:
    """REQ-048: protocol adapter from screenshot-pixel space (what the AI sees
    and emits) to CSS-pixel space (what CDP Input.dispatchMouseEvent accepts).

    Deterministic unit conversion — same category as Celsius<->Fahrenheit.
    Identity when image and viewport are already the same size (DPR=1).
    """
    if image_width <= 0 or image_height <= 0:
        return x, y
    css_x = round(x * viewport_width / image_width)
    css_y = round(y * viewport_height / image_height)
    return css_x, css_y


def _check_coord_space_anomaly(
    x: int, y: int,
    image_width: int, image_height: int,
    inner_width: int, inner_height: int,
    step_idx: int, dpr: float | None = None,
) -> None:
    """REQ-466: detect 'AI emitted a click coordinate in CSS space when the
    screenshot is in device-pixel space' confusion. Log-only — does NOT
    reject the click (responsive layouts legitimately move right-half
    targets to centre/left at smaller breakpoints; semantic rejection
    would cause infinite retries on legitimate clicks).

    dpr is now optional. The caller used to
    pass `image_width / max(viewport_width, 1)` as dpr, which is just
    scale_x — making logs misleading. When the actual devicePixelRatio
    isn't available, we skip the dpr term in the no-confusion check and
    rely on scale_x / scale_y alone (functionally equivalent — at DPR=2
    on Retina, both scales are ~2).

    Heuristic (ratio-based, replaces the earlier ±5% band):
      - skip if dims are degenerate (≤0)
      - skip if image-to-viewport scale is ≤1.05 on both axes AND dpr
        (when known) is ≤1.05 — no material space difference, no
        confusion possible
      - else if the coords fit inside the CSS viewport, log a
        coord_space_confusion_suspected warning.
    """
    if min(image_width, image_height, inner_width, inner_height) <= 0:
        return
    scale_x = image_width / inner_width
    scale_y = image_height / inner_height
    dpr_ok = (dpr is None) or (dpr <= 1.05)
    if scale_x <= 1.05 and scale_y <= 1.05 and dpr_ok:
        return
    fits_css = (0 <= x <= inner_width) and (0 <= y <= inner_height)
    if fits_css:
        dpr_str = f"{dpr:.2f}" if dpr is not None else "unknown"
        logger.warning(
            "REQ-466 coord_space_confusion_suspected step=%d coords=(%d,%d) "
            "inner=(%d,%d) image=(%d,%d) dpr=%s scale=(%.2f,%.2f)",
            step_idx + 1, x, y, inner_width, inner_height,
            image_width, image_height, dpr_str, scale_x, scale_y,
        )


def _scroll_position_suffix(data: dict, direction: str) -> str:
    """REQ-524 A: render the page-position telemetry suffix.

    Returns ' pos=N%' / ' at_bottom' / ' at_top' (with a leading space),
    or '' if the extension didn't send the required dimension keys
    (back-compat with pre-REQ-524 extensions that haven't been reloaded
    yet, AND with the REQ-524 container-scroll path which intentionally
    omits these keys).

    The denominator is `pageHeight - viewportHeight`
    (the scrollable range), NOT `pageHeight - 1`. In real browsers
    `scrollY` maxes out at `pageHeight - innerHeight`; using `pageHeight`
    as denominator structurally never reaches 100% on a real page.
    Requires the extension to send `viewportHeight` / `viewportWidth`;
    when absent (old extension or container path) the helper degrades
    to no suffix.
    """
    if direction in ("up", "down"):
        page = data.get("pageHeight")
        vp = data.get("viewportHeight")
        pos = data.get("scrollY")
        if not isinstance(page, (int, float)) or page <= 0:
            return ""
        if not isinstance(vp, (int, float)) or vp <= 0:
            return ""  # no denominator → no suffix
        if not isinstance(pos, (int, float)):
            return ""
        # when the page is no taller than the viewport,
        # there is nothing to scroll. Return no suffix rather than
        # reporting at_top on an unscrollable page (the JS cascade would
        # report SCROLL_NO_PROGRESS in this case, so this branch is a
        # safety net for payloads that bypass the cascade).
        if page <= vp:
            return ""
        scrollable = max(1, page - vp)
        # at_top / at_bottom take precedence over pos= rendering so the
        # AI gets the cleanest semantic signal.
        if pos <= 1:
            return " at_top"
        if pos + 1 >= scrollable:
            return " at_bottom"
        pct = round(pos / scrollable * 100)
        if pct >= 99:
            return " at_bottom"
        if pct <= 1:
            return " at_top"
        return f" pos={pct}%"
    # Horizontal symmetric.
    page = data.get("pageWidth")
    vp = data.get("viewportWidth")
    pos = data.get("scrollX")
    if not isinstance(page, (int, float)) or page <= 0:
        return ""
    if not isinstance(vp, (int, float)) or vp <= 0:
        return ""
    if not isinstance(pos, (int, float)):
        return ""
    # see vertical branch comment.
    if page <= vp:
        return ""
    scrollable = max(1, page - vp)
    if pos <= 1:
        return " at_left"
    if pos + 1 >= scrollable:
        return " at_right"
    pct = round(pos / scrollable * 100)
    if pct >= 99:
        return " at_right"
    if pct <= 1:
        return " at_left"
    return f" pos={pct}%"


def _summarize_scroll_result(result: dict | None, direction: str) -> str:
    """REQ-475: render a scroll_result into a step_actions line.

    The cascade (window → container → CDP wheel) emits {changed, method, ...}.
    The summary string ends up in `step_actions` and is read by the done-
    handler gate (REQ-455, lands in PR 4) to refuse `done(pass)` on a
    scroll step that made no progress.  Even before that gate ships, the
    string lets a human reading run logs see what happened.

    Keys recognized:
      method = window | window-snap | container | wheel | none
      changed = bool
      deltaY / deltaX / scrollY / scrollX = numeric
      pageHeight / pageWidth = numeric (REQ-524 A)

    REQ-524 A: success strings now end with a position suffix —
      ' pos=N%' (mid-page), ' at_top' / ' at_bottom' / ' at_left' /
      ' at_right' (at the boundary) — so the AI knows whether to
      keep scrolling without inferring it from the screenshot alone.

    Returns:
      "scrolled:{method} dy={delta} pos=N%" on success
      "scrolled:window-snap dy={delta} at_bottom" when REQ-524 C snap fired
      "SCROLL_NO_PROGRESS direction={dir} method={method}" on cascade-exhausted
      "timeout" when the extension didn't reply
    """
    # `None` is the explicit timeout signal from _wait_for_message; an empty
    # dict means a message was received but had no payload (still a 'no
    # progress' result, not a timeout). Use `is None` rather than truthiness.
    if result is None:
        return "timeout"
    data = result.get("data", {}) or {}
    changed = bool(data.get("changed"))
    method = data.get("method", "unknown")
    # method="wheel_dispatched" means the extension fired a
    # CDP mouseWheel but window scrollY did not move >4px — could be an
    # internal-container scroll (legitimate progress invisible at the
    # window level) or a no-op. Either way `changed` is false so the
    # SCROLL_NO_PROGRESS sentinel fires and the orchestrator's vision
    # diff (REQ-455 done-handler gate, PR 4) decides.
    if not changed or method in ("none", "wheel_dispatched"):
        return f"SCROLL_NO_PROGRESS direction={direction} method={method}"
    suffix = _scroll_position_suffix(data, direction)
    if direction in ("up", "down"):
        delta = data.get("deltaY")
        head = f"scrolled:{method} dy={delta}" if delta is not None else f"scrolled:{method}"
    else:
        delta = data.get("deltaX")
        head = f"scrolled:{method} dx={delta}" if delta is not None else f"scrolled:{method}"
    return head + suffix


_ADJUST_RE = re.compile(r"adjust[:\s]+(-?\d+)[,\s]+(-?\d+)")


# REQ-521 — interim Option A intent router (deferred proper version is REQ-457
# in PR 4 — a full 5-class classifier).  The matrix confirmation prompt baked
# into _confirm_click_position is the RIGHT prompt for demo-style "click
# Rarely in the DCA row" matrix steps because it forces falsifiable row +
# column evidence before any 'confirm' verdict.  But it is the WRONG prompt
# for plain action-click steps like "click Next" or "click Clear form": the
# step has no row/column structure, the AI cannot satisfy the row requirement,
# and it defaults to issuing 'adjust' indefinitely until MAX_CONFIRMATION_ROUNDS
# exhausts and the click is never dispatched.  Observed twice during demo
# v3 runs 2026-05-28 (step 6 "Click Clear form" and step 36 "Click Next").
#
# Conservative classifier: returns "ACTION_CLICK" only if the step text BOTH
# starts with an action-verb pattern AND ends near a button-like target word,
# AND does NOT contain matrix vocabulary.  Anything ambiguous falls through to
# "OTHER" which keeps the existing matrix-strict prompt — zero REQ-421
# regression.  The proper REQ-457 router (PR 4) supersedes this.

# REQ-521: TYPE-verb early-reject. Without this,
# relaxing the click-verb anchor would let "Type 'click submit'" route to the
# simple prompt and silently misclick. _TYPE_VERB_RE is anchored at the start
# because TYPE steps always begin with the verb.
_TYPE_VERB_RE = re.compile(
    r"^(?:\d+[\.\)]\s*)?(?:type|enter|input|fill)\b",
    re.IGNORECASE,
)

# REQ-521: anchor REMOVED. The step text
# "In the modal, click the red Clear form confirmation button" failed under
# the ^ anchor — exactly the production failure shape we are trying to fix.
# Type-verb steps are gated by _TYPE_VERB_RE above so the relaxed anchor
# doesn't introduce Trojan matches via "type 'click here'".
_ACTION_CLICK_VERBS_RE = re.compile(
    r"\b(click|tap|press|select|hit|push|choose)\b",
    re.IGNORECASE,
)

# Button-like targets the AI emits or that appear in user-authored test
# scripts.  Conservative — these are unambiguous CTAs that have no row/column
# structure.  Numbered ratings ("the 3 option", "rating 2") are EXCLUDED
# precisely because they DO appear in matrix questions and would route the
# wrong way if matched.
# Removed `menu` and `tab` (too broad / ambiguous —
# panels and tabs can appear inside matrix UIs).
_ACTION_CLICK_TARGETS_RE = re.compile(
    r"\b("
    r"next|previous|prev|back|continue|done|finish|"
    r"submit|send|save|cancel|close|dismiss|"
    r"clear(?:\s+the)?\s+form|clear|reset|"
    r"ok|okay|confirm|accept|decline|reject|"
    r"sign\s*in|sign\s*up|log\s*in|login|logout|sign\s*out|"
    r"apply|update|create|add|delete|remove|edit|"
    # REQ-521 demo-fix: ADDED `checkbox` and `radio button`
    # as action targets — they were ONLY in matrix vocab before, which
    # meant a step like "Click the 'I agree' checkbox" failed BOTH
    # vetoes (no row/column word OR no target word). With matrix
    # vocab no longer claiming bare `checkbox`, it must qualify here
    # as a target instead. Honest matrix checkbox steps still route
    # OTHER via the explicit "in the X row" / "column N" structural
    # words; this only catches the bare CTA case.
    r"checkbox|radio\s+button|"
    r"button|link"
    r")\b",
    re.IGNORECASE,
)

# Matrix vocabulary — if any of these appear, force the strict row/column
# prompt even if the step also has action verbs.  REQ-421 protection.
# The production-failure narrowing (2026-05-29) supersedes the earlier expansion:
# the earlier expansion (ordinals + option/choice/question + bare
# checkbox/radio button) was TOO broad and routed single CTAs into the
# unsatisfiable matrix-strict path, exhausting confirmation rounds on
# bare consent checkboxes. Matrix vocab now keys ONLY on explicit
# positional words; honest matrix steps must name the structure
# ("in the X row" / "in column N" / "in the grid").  Implicit matrix
# steps without positional words (e.g. "Click the third option") now
# route to ACTION_CLICK — an accepted tradeoff until REQ-457 LLM
# classifier supersedes.
_MATRIX_VOCAB_RE = re.compile(
    r"\b("
    r"row|column|cell|grid|matrix|table|"
    r"scale\s+of|"
    r"rating|stars?|rate(?:\s+the)?|"
    r"\d+\s*(?:out\s*of|/)\s*\d+|"
    r"\bnth\b"
    # REQ-521 demo-fix: REMOVED `radio button`, `checkbox`, ordinals
    # (first..fifth), `option`, `choice`, `question`.  Production failure
    # 2026-05-29 step 14 — bare "Click the X checkbox" routed to OTHER
    # (matrix-strict), the AI could not satisfy the row/column gate on
    # a standalone checkbox, 9 rounds exhausted, run finished without
    # click_at. These vocab words match too broadly: a single CTA
    # checkbox / radio / "first Next button" / "Choose the option to
    # clear the form" all got swept into the matrix path. REQ-421
    # row/column safety remains protected by the explicit positional
    # words (row|column|cell|grid|matrix|table|scale\s+of) which DO
    # appear in any honest matrix step. REQ-457 LLM classifier
    # eventually supersedes this entirely.
    r")\b",
    re.IGNORECASE,
)


def _build_show_marker_msg(sub_step: int, css_x: int, css_y: int,
                           step_intent: str, round_idx: int) -> dict:
    """REQ-518 unit-testable extraction of the show_marker WS
    payload construction.

    REQ-518 (2026-05-29): pass `roundIdx`
    unconditionally for ALL step intents. The original conditional
    (ACTION_CLICK only) was an un-requested scope limit —
    "preserve REQ-421's red anchor on matrix" — which made the matrix
    path silently fail on red-when-selected checkboxes (red marker on
    red checkbox = invisible). Decision: all paths rotate, all 5
    variants in the palette. v3 (green crosshair, no ring) included
    despite the missing ring on dense grids — single palette is
    architecturally cleaner, and if a round burns on v3 the next round
    moves to v4 which has the ring. content.js handles missing /
    invalid roundIdx by defaulting to v0, so this stays safe for
    future intent strings we haven't taught the helper.

    Note: content.js renders round 0 as v0 (red ring + crosshair) — REQ-538
    standardized all variants to the same shape (solid ring + crosshair,
    transparent center). Only color rotates per round for background
    contrast. We pass roundIdx so the extension can pick the color class
    and log it for telemetry parity across paths.

    `step_intent` is intentionally kept in the signature even though it
    is no longer read: removing
    it would force caller + 6 test updates without behavioural benefit,
    and re-adding it later as a rotation gate would just re-introduce
    the exact bug REQ-518 fixed. Keeping the param + a comment is
    the lowest-blast-radius signal that "intent does not gate rotation;
    don't try to re-narrow it here."
    """
    # step_intent: intentionally unused per REQ-518 (see docstring).
    _ = step_intent  # silence static analyzers without changing arity
    return {
        "type": "show_marker",
        "step": sub_step,
        "x": css_x,
        "y": css_y,
        "roundIdx": round_idx,
    }


def _build_hide_marker_msg(step: int, generation_id=None) -> dict:
    """REQ-542: hide_marker WS payload (testable). generationId (REQ-467) scopes
    the hide to a specific show so a straggling hide can't tear down a later marker."""
    msg = {"type": "hide_marker", "step": step}
    if generation_id is not None:
        msg["generationId"] = generation_id
    return msg


def _accept_confirm_verdict(step_intent: str, row_match: bool, col_match: bool) -> bool:
    """REQ-521 unit-testable extraction of the verdict-acceptance
    gate logic.  The full `_confirm_click_position` is too entangled with
    WebSocket I/O and asyncio to mock end-to-end; pulling this small pure-
    function out lets pytest verify the per-intent acceptance contract in
    isolation.

    Returns True iff a "confirm" verdict should be accepted given the step
    intent and the (matrix-prompt-only) row/col evidence flags.

      - ACTION_CLICK (REQ-521): accept unconditionally. The simple prompt
        doesn't ask for row/col; the soft 'on:' / target_desc mismatch
        check is observability-only and does not gate acceptance.
      - OTHER (REQ-421 matrix-strict): require BOTH row_match AND col_match
        — the 2026-05-23 Monthly-vs-Rarely safety contract.
    """
    if step_intent == "ACTION_CLICK":
        return True
    return bool(row_match and col_match)


def _classify_step_intent(step_text: str) -> str:
    """REQ-521: conservative leading-verb classifier for confirmation-prompt
    routing.

    Returns:
      "ACTION_CLICK" — step is a simple click on a labelled CTA (Next, Submit,
        Clear form, Sign In, etc.).  Use a single-question prompt that asks
        only whether the ring is on the named control.
      "OTHER"        — anything else (matrix clicks, vague clicks, types,
        scrolls, navigates).  Use the existing strict row/column prompt.

    The classifier is intentionally conservative — anything ambiguous falls
    through to "OTHER" so the existing matrix-strict prompt protects
    REQ-421's row/column safety.  False positives that route a matrix step
    to the simple prompt are the only failure that could bypass the safety
    net; false negatives (matrix steps STAYING on the strict prompt) are
    harmless to demo success.

    TYPE-verb early-reject so a relaxed
    click-verb regex (no ^ anchor) can't match Trojan strings like
    'type "click submit"'.  Matrix-vocab list expanded with ordinal terms
    + option/choice/question to catch semantic matrix steps.
    """
    if not step_text or not isinstance(step_text, str):
        return "OTHER"
    s = step_text.strip()
    # TYPE-verb early reject — guards the relaxed click-verb regex.
    if _TYPE_VERB_RE.search(s):
        return "OTHER"
    # Matrix vocabulary always wins; never route a matrix step to the simple
    # prompt even if it also has an action verb.
    if _MATRIX_VOCAB_RE.search(s):
        return "OTHER"
    if not _ACTION_CLICK_VERBS_RE.search(s):
        return "OTHER"
    if not _ACTION_CLICK_TARGETS_RE.search(s):
        return "OTHER"
    return "ACTION_CLICK"


def _extract_label(reply: str, key_regex: str) -> str:
    """REQ-421: extract the value following 'row:' or 'col(umn):' from the
    AI's confirmation reply. Case-insensitive; tolerant of leading/trailing
    whitespace and asterisks/dashes the AI sometimes adds for emphasis.

    Returns the label stripped, or empty string if not found.
    """
    pattern = re.compile(
        rf"^\s*[\*\-]*\s*{key_regex}\s*[:\-]\s*(.+?)\s*$",
        re.IGNORECASE | re.MULTILINE,
    )
    m = pattern.search(reply)
    if not m:
        return ""
    # Strip wrapping quotes/asterisks the AI may add ("Rarely" or **Rarely**)
    val = m.group(1).strip()
    return val.strip("'\"*` ").strip()


def _label_overlap(ai_label: str, step_lower: str, step_text: str) -> bool:
    """REQ-430: lenient row/column match for REQ-421 evidence verification.

    AI's stated label may be a SUPERSET of what step_text says (AI reads the
    full visible form text; user often quotes a shorter identifier). Accept
    a match if ANY of these hold:
      1. ai_label is substring of step (strict, REQ-421 original)
      2. Any user-quoted phrase (>=8 chars) from step_text appears in
         ai_label — the canonical identifier the user wrote
      3. ai_label's first 30 chars appear in step (reverse substring)

    Returns False on empty / no-match.
    """
    if not ai_label:
        return False
    ai_lower = ai_label.lower()
    # 1. strict
    if ai_lower in step_lower:
        return True
    # 2. quoted phrase from step appears in ai_label
    for q in re.findall(r"'([^']{8,})'|\"([^\"]{8,})\"", step_text or ""):
        phrase = (q[0] or q[1]).lower()
        if phrase and phrase in ai_lower:
            return True
    # 3. ai_label's first ~30 chars (trimmed) appear in step
    if len(ai_lower) >= 25:
        prefix = ai_lower[:30].rstrip()
        if len(prefix) >= 20 and prefix in step_lower:
            return True
    return False


def _extract_verdict(reply_lower: str) -> str:
    """REQ-421+428: extract the verdict line from the AI's confirmation reply.

    Looks for a standalone 'confirm', 'adjust X Y', or 'need_context'
    (REQ-428). Returns one of 'confirm', 'adjust', 'need_context', or ''
    if no clear verdict is present.
    """
    # Look at each line; the verdict is typically the last non-empty line
    # after row: and column: lines.
    for line in reversed([ln.strip() for ln in reply_lower.split("\n")]):
        if not line:
            continue
        # Strip leading bullet/dash punctuation
        bare = line.lstrip("*-•").strip()
        if bare.startswith("confirm"):
            return "confirm"
        if bare.startswith("adjust"):
            return "adjust"
        # REQ-428: accept both 'need_context' and 'need context' (with space)
        if bare.startswith("need_context") or bare.startswith("need context"):
            return "need_context"
    return ""


async def _confirm_click_position(
    ai_x, ai_y, target_desc, step_text,
    image_width, image_height, viewport_width, viewport_height,
    ws_send, ws_receive_queue, run, iteration,
    viewport_dpr=None,
):
    """REQ-052: pre-click confirmation loop.

    For up to MAX_CONFIRMATION_ROUNDS rounds: show marker → take screenshot
    → ask AI to confirm or adjust → repeat.

    Returns a dict with: confirmed (bool), x (int), y (int),
    image_width, image_height, viewport_width, viewport_height,
    last_screenshot_b64. The image/viewport dims are updated per round
    so the caller's subsequent CDP translation uses the latest values
    (handles mid-loop window resizes).

    The marker-visible screenshot from the last confirmation round is
    returned so failure evidence shows WHY the AI rejected the position
    (observability regression).

    Marker cleanup is guaranteed via try/finally — even on cancellation,
    exception, or any early-return path, hide_marker is sent before
    propagating up.

    Each round uses a unique sub-step number (iteration*1000 + round_idx)
    for WS message keying, so stale messages from one round can't pop on
    a later round's await (WS race condition).
    """
    # defensive clamp of the AI's INITIAL proposal
    # to the known image bounds, in case it hallucinated wildly out-of-frame
    # coordinates. Subsequent rounds clamp adjusts the same way; this
    # protects round 0 from rendering an off-screen marker that wastes
    # an OpenAI call and confuses the visual confirmation.
    if image_width > 0 and image_height > 0:
        current_x = max(0, min(int(ai_x), image_width - 1))
        current_y = max(0, min(int(ai_y), image_height - 1))
    else:
        current_x, current_y = int(ai_x), int(ai_y)
    cur_img_w, cur_img_h = image_width, image_height
    cur_vp_w, cur_vp_h = viewport_width, viewport_height
    last_screenshot_b64 = None
    # REQ-467: track the last show_marker generationId so the finally-block
    # hide_marker only tears down the matching marker, never a later step's.
    last_marker_generation_id = None
    # REQ-428: step-local context extracted by a previous need_context macro.
    # When AI says column header isn't visible, backend scrolls up, vision-
    # extracts the headers, scrolls back, and stores the result here. Lives
    # in this function's local scope only (cleared on return). The next
    # iteration's confirm_user prompt injects this so AI can identify the
    # correct column even without the header being visible. NO inter-step
    # memory: backend state caching was rejected (2026-05-24).
    extracted_context = None
    # REQ-521: hoist the classifier to BEFORE the
    # loop. Originally `step_intent = _classify_step_intent(step_text)` was
    # placed AFTER the marker-message construction that already read
    # step_intent — Python's function-scope assignment rule turned every
    # round 0 into an UnboundLocalError, crashing 100% of click
    # confirmations. step_text is loop-invariant; one call is also faster
    # than calling it 9× per step.
    step_intent = _classify_step_intent(step_text)
    try:
        for round_idx in range(MAX_CONFIRMATION_ROUNDS + 1):
            # unique sub-step per round so a late
            # WS reply from round N doesn't satisfy round N+1's await.
            sub_step = iteration * 1000 + round_idx
            # 1. Translate image-pixel -> CSS-pixel using CURRENT dims (may
            # have updated last round if user resized window mid-loop).
            css_x, css_y = _to_css(current_x, current_y, cur_img_w, cur_img_h,
                                   cur_vp_w, cur_vp_h)
            # REQ-538: per-marker COORD_TRACE — same schema as the click
            # trace in _execute_tool so a side-by-side log comparison shows
            # marker + click using identical math on any user's machine.
            # visual_scale = 'unknown' until REQ-539 plumbs the real
            # visualViewport.scale from the extension
            # (never emit a synthetic value).
            logger.info(
                "COORD_TRACE marker step=%s round=%d ai=(%s,%s) css=(%s,%s) "
                "img=%sx%s vp=%sx%s dpr=%s visual_scale=%s",
                iteration, round_idx, current_x, current_y, css_x, css_y,
                cur_img_w, cur_img_h, cur_vp_w, cur_vp_h,
                viewport_dpr if viewport_dpr is not None else "unknown",
                "unknown",
            )
            # 2. Show marker. Extension replies {ok:bool, ...}.
            # REQ-518: ACTION_CLICK steps get
            # roundIdx so content.js cycles the 5 COLOR variants per round
            # (REQ-538: shape now standardized — only color rotates). OTHER
            # (matrix) steps still OMIT roundIdx so REQ-421 always sees v0
            # (red), preserving the matrix row/column visual contract.
            # Construction lives in _build_show_marker_msg() so pytest can
            # prove the intent-dependent contract.
            await ws_send(_build_show_marker_msg(
                sub_step, css_x, css_y, step_intent, round_idx,
            ))
            marker_result = await _wait_for_message(
                "marker_result", sub_step, ws_receive_queue, timeout=3, run=run)
            if marker_result is None:
                logger.warning("REQ-052 round %d: show_marker timed out", round_idx)
                return {"confirmed": False, "x": current_x, "y": current_y,
                        "image_width": cur_img_w, "image_height": cur_img_h,
                        "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                        "last_screenshot_b64": last_screenshot_b64}
            # REQ-426 fix: _wait_for_message returns msg.get("data") already
            # (orchestrator.py:309) — calling .get("data") a SECOND time here
            # always returned {} because there's no nested "data" key inside the
            # data dict. Bug silently false-passed every marker_result (mr_data
            # was {}, mr_data.get("ok") was None, `None is False` was False, so
            # the "extension show_marker failed" check never fired). marker_result
            # IS the data dict; use it directly.
            mr_data = marker_result if isinstance(marker_result, dict) else {}
            if mr_data.get("ok") is False:
                logger.warning("REQ-052 round %d: extension show_marker failed: %s",
                               round_idx, mr_data.get("error", "no_active_tab"))
                return {"confirmed": False, "x": current_x, "y": current_y,
                        "image_width": cur_img_w, "image_height": cur_img_h,
                        "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                        "last_screenshot_b64": last_screenshot_b64}
            # REQ-467: capture the generationId so the hide_marker we send
            # later matches this specific show. Without it, a hide from a
            # straggling earlier round could tear down a later marker.
            gen = mr_data.get("generationId")
            if gen is not None:
                last_marker_generation_id = gen
            # 3. Brief pause for the page to actually render the marker before
            # we snapshot it; fast SPAs sometimes snapshot pre-paint otherwise.
            await asyncio.sleep(0.3)
            # 4. Take a fresh screenshot showing the marker. REQ-557: keep_marker=True opts this
            # capture OUT of the unconditional marker-clear — the REQ-052 confirm loop DELIBERATELY
            # screenshots its own marker for the model to confirm, so it must NOT be cleared here.
            await ws_send({"type": "take_screenshot", "step": sub_step, "keep_marker": True})
            ss_data = await _wait_for_message(
                "screenshot_result", sub_step, ws_receive_queue, timeout=15, run=run)
            if ss_data is None:
                logger.warning("REQ-052 round %d: screenshot timeout", round_idx)
                return {"confirmed": False, "x": current_x, "y": current_y,
                        "image_width": cur_img_w, "image_height": cur_img_h,
                        "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                        "last_screenshot_b64": last_screenshot_b64}
            # REQ-426 fix: _wait_for_message returns msg.get("data") already
            # (orchestrator.py:309) — the previous `ss_result.get("data", {})`
            # was discarding the real screenshot because there's no nested
            # "data" key INSIDE the data dict. Caused every REQ-052 confirmation
            # loop screenshot to be treated as null, aborting every coord-action
            # step with confirmation_unverified for ~20 test rounds (2026-05-22
            # through 2026-05-24). Use the value directly.
            ss_data = ss_data or {}
            # REQ-057: extension sends screenshot=None on no_active_tab —
            # dict.get default doesn't catch that, so coerce with `or ""`.
            screenshot_b64 = ss_data.get("screenshot") or ""
            if not screenshot_b64:
                logger.warning(
                    "REQ-052 round %d: extension returned no screenshot "
                    "(no_active_tab?) — bailing out", round_idx)
                return {"confirmed": False, "x": current_x, "y": current_y,
                        "image_width": cur_img_w, "image_height": cur_img_h,
                        "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                        "last_screenshot_b64": last_screenshot_b64}
            if "," in screenshot_b64:
                screenshot_b64 = screenshot_b64.split(",", 1)[1]
            last_screenshot_b64 = screenshot_b64
            # Re-read BOTH image dims AND viewport dims from this fresh
            # screenshot (stale viewport math).
            try:
                img_bytes = base64.b64decode(screenshot_b64)
                cur_img_w, cur_img_h = _png_dimensions(img_bytes)
            except Exception:
                pass  # keep previous values
            vp = ss_data.get("viewport", {})
            cur_vp_w = vp.get("width", cur_vp_w)
            cur_vp_h = vp.get("height", cur_vp_h)
            # 5. Ask AI to confirm or adjust.
            # REQ-521: step_intent is now classified BEFORE
            # this loop (~line 1693). step_text is loop-invariant; classifying
            # it once is both correct (no UnboundLocalError) and ~9× cheaper.
            # REQ-521: log telemetry on every round so
            # we can debug which path each step actually took during the
            # pilot / demo prep runs.
            # coerce target_desc to str BEFORE slicing.
            # A non-string truthy value (dict, int) would TypeError on [:60]
            # and crash the confirmation loop. Guard via str() instead of
            # isinstance() so the telemetry path stays diagnostic, not gating.
            _target_telemetry = (
                str(target_desc)[:60] if target_desc else None
            )
            logger.info(
                "REQ-521 step_intent=%s round=%d step=%r target=%r",
                step_intent, round_idx, str(step_text)[:60], _target_telemetry,
            )
            # REQ-518: marker color/style
            # rotates per round on the ACTION_CLICK path only (roundIdx is
            # omitted for matrix steps so they always see v0 = red
            # dashed ring + crosshair). System prompt mentions the round-0
            # default explicitly so round-0 confirmations (~80% of the
            # happy path) still benefit from the strong visual anchor; the
            # qualifier about later-round variation covers the ACTION_CLICK
            # rounds 1-4 honestly.
            confirm_system = (
                "You are TestRobin's pre-click confirmation reviewer.\n"
                f"The screenshot shows a high-contrast visual marker overlay "
                f"at the proposed click location. On the first round the "
                f"marker is a dashed red ring with a red crosshair; on later "
                f"rounds (action-click steps only) the color and shape may "
                f"change between blue, magenta, green, or orange variants so "
                f"each round is visually distinct.\n"
                f"Image size: {cur_img_w}×{cur_img_h} screenshot pixels.\n"
            )
            # REQ-421 phase 1: evidence-based confirmation. The previous prompt
            # ("does the ring land on the target?") let the AI pattern-match
            # "confirm" without actually reading the surrounding labels —
            # verified by the 2026-05-23 matrix test where the ring was on
            # the Monthly column when asked for Rarely and the AI confirmed
            # anyway. The new prompt requires the AI to FIRST state the row
            # label and column header (the falsifiable intermediate evidence)
            # BEFORE issuing the verdict, then the backend substring-checks
            # both against the target description. The AI cannot produce
            # "confirm" without putting checkable claims on record first.
            # REQ-428: extracted_context is injected when a previous round in
            # THIS step used need_context to scroll up and recover headers.
            # Lives in this function's local scope only; cleared when this
            # call returns. NO inter-step memory (decided 2026-05-24:
            # inter-step caching is a silent-false-positive risk).
            context_prefix = ""
            if extracted_context:
                context_prefix = (
                    f"\n\nSTEP-LOCAL CONTEXT (extracted from a previous "
                    f"scroll-up of this same step): {extracted_context}\n"
                    f"Use this header list to identify the correct column "
                    f"even if the headers themselves are not visible in the "
                    f"current viewport.\n"
                )
            if step_intent == "ACTION_CLICK":
                # REQ-521: simple prompt for action-click steps (Next, Submit,
                # Clear form, Sign In etc.).  No row/column gymnastics — the
                # step has no matrix structure, asking for row/column makes
                # the AI default to 'adjust' indefinitely.  Single-question
                # prompt; backend parser still understands 'confirm' / 'adjust'.
                # Removed "EXACTLY ONE LINE" contradiction
                # (the format is two lines: on: + verdict). Generic marker
                # language so it stays accurate across all REQ-518 variants.
                confirm_user = (
                    f"For step: {step_text}\n\n"
                    f"You proposed clicking at the position now marked with the "
                    f"visual marker overlay (target: {target_desc!r}). "
                    f"The marker may be a coloured ring, a crosshair, or both — "
                    f"its color and shape vary per round so each round is "
                    f"distinct.\n\n"
                    f"Look at the screenshot.  Is the marker inside, on, or "
                    f"clearly touching the control labelled {target_desc!r} "
                    f"(button or link)?  Read the control's label in the image "
                    f"before answering — name what you see the marker is on.\n\n"
                    f"Reply with EXACTLY TWO LINES in this format "
                    f"(no other text, no row/column structure — this is a "
                    f"single control click, not a matrix click):\n"
                    f"  on: <text label of the control the marker is on>\n"
                    f"  <verdict>\n\n"
                    f"where <verdict> is EXACTLY ONE of:\n"
                    f"  confirm        — the marker is on the requested control\n"
                    f"  adjust X Y     — to move the marker (integers in "
                    f"SCREENSHOT pixel space; e.g. \"adjust 1180 540\")\n\n"
                    f"HONESTY RULES:\n"
                    f"- If the control labelled {target_desc!r} is unambiguously "
                    f"visible AND the marker overlaps it, choose confirm.  Do "
                    f"NOT hedge into adjust for sub-pixel positioning if the "
                    f"control is the obvious target.\n"
                    f"- If the marker is on a different control, output adjust "
                    f"with coordinates closer to the requested label.\n"
                    f"- Do NOT output 'need_context' — that path is for "
                    f"matrix-column lookups and does not apply here."
                )
            else:
                # REQ-421 strict matrix prompt — unchanged.  Routes here when
                # the step is a matrix click ("click Rarely in the DCA row")
                # or anything else the conservative classifier can't claim as
                # ACTION_CLICK.
                # Matrix path always shows v0 (red dashed
                # ring + crosshair) because roundIdx is omitted for
                # OTHER step_intent. So the strong "dashed red ring" visual
                # anchor is fine to use here verbatim — REQ-518's variant
                # rotation only affects the ACTION_CLICK path.
                confirm_user = (
                    f"For step: {step_text}{context_prefix}\n\n"
                    f"You proposed clicking at the position now marked with a "
                    f"dashed red ring (target: {target_desc!r}).\n\n"
                    f"Reply in EXACTLY this format (three lines, no other text):\n"
                    f"  row: <the row label nearest the red ring>\n"
                    f"  column: <the column header DIRECTLY ABOVE the red ring "
                    f"that you can SEE in the image (or in the step-local context "
                    f"above), OR 'not_visible' if no column header is visible AND "
                    f"no context was provided, OR 'n/a' if this UI has no columns>\n"
                    f"  <verdict>\n\n"
                    f"where <verdict> is EXACTLY ONE of:\n"
                    f"  confirm        — only if BOTH row AND column match the "
                    f"step's requirements\n"
                    f"  adjust X Y     — to move the ring (integers in SCREENSHOT "
                    f"pixel space; e.g. \"adjust 1180 540\")\n"
                    f"  need_context   — REQ-428: column header is not visible in "
                    f"this view AND no step-local context was provided. Trigger "
                    f"backend to scroll up and extract column headers, then retry.\n\n"
                    f"HONESTY RULES (REQ-428, mandatory):\n"
                    f"- DO NOT issue \"confirm\" unless row AND column EXACTLY match "
                    f"the step's requirements AND you can SEE (or have CONTEXT for) "
                    f"the column.\n"
                    f"- If column is 'not_visible', you MUST output 'need_context' "
                    f"or 'adjust X Y' — NEVER 'confirm'.\n"
                    f"- Do NOT guess the column based on horizontal position alone. "
                    f"If you can't read the header text, say 'not_visible' and "
                    f"output 'need_context'."
                )
            messages = [
                {"role": "system", "content": confirm_system},
                {"role": "user", "content": [
                    {"type": "text", "text": confirm_user},
                    {"type": "image_url", "image_url": {
                        "url": f"data:image/png;base64,{screenshot_b64}",
                        "detail": "high",
                    }},
                ]},
            ]
            # asyncio.get_event_loop() is deprecated
            # inside coroutines on 3.10+; get_running_loop() is the modern API.
            loop = asyncio.get_running_loop()
            try:
                # REQ-434: provider dispatch — same env vars as the main
                # agent call so the confirmation loop runs on the same
                # model the agent did.
                resp = await loop.run_in_executor(
                    None,
                    lambda: _provider_call_chat(
                        "agent", messages, max_completion_tokens=200, timeout=60,
                    ),
                )
            except Exception as exc:
                logger.warning("REQ-052 round %d: confirm call failed: %s", round_idx, exc)
                return {"confirmed": False, "x": current_x, "y": current_y,
                        "image_width": cur_img_w, "image_height": cur_img_h,
                        "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                        "last_screenshot_b64": last_screenshot_b64}
            if resp.status_code != 200:
                logger.warning("REQ-052 round %d: confirm HTTP %d", round_idx, resp.status_code)
                return {"confirmed": False, "x": current_x, "y": current_y,
                        "image_width": cur_img_w, "image_height": cur_img_h,
                        "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                        "last_screenshot_b64": last_screenshot_b64}
            reply = (resp.json().get("choices", [{}])[0]
                     .get("message", {}).get("content", "") or "").strip()
            reply_lower = reply.lower()
            logger.info("REQ-052 round %d at (%d,%d): %r",
                        round_idx, current_x, current_y, reply[:200])

            # REQ-421 phase 1: parse evidence-based reply. Expected three-line
            # format: "row: X", "column: Y", verdict (confirm | adjust X Y).
            # Backend substring-checks the AI's stated row + column against
            # step_text (case-insensitive); if the AI issued "confirm" but
            # the evidence doesn't match the step, REJECT the confirm and
            # treat as adjust-without-coords (continue with current coords;
            # next round gives the AI another chance with the same marker).
            ai_row = _extract_label(reply, "row")
            ai_col = _extract_label(reply, "col(?:umn)?")
            # REQ-521: also parse the ACTION_CLICK simple-prompt "on: <label>"
            # evidence line so we can log mismatches between the AI's stated
            # label and the target_desc.  Soft signal only — does NOT gate
            # the verdict (the prompt asks for it; the orchestrator surfaces
            # disagreement in logs so a human reading run logs can spot
            # hallucinated 'on:' lines paired with 'confirm').
            ai_on_label = _extract_label(reply, "on")
            # Explicit isinstance check so a None / dict /
            # int target_desc (defensive against caller drift) doesn't crash
            # the confirmation loop via AttributeError on .lower().
            if (step_intent == "ACTION_CLICK" and ai_on_label and
                    isinstance(target_desc, str) and target_desc.strip()):
                # Lenient substring: AI may say 'the Submit button' when
                # target_desc is 'Submit', or 'Clear form link' vs
                # 'Clear form'. Only warn when there's no overlap at all.
                ai_on_lower = ai_on_label.lower()
                tgt_lower = target_desc.lower().strip().strip("\"'")
                # Strip 'the ' prefix and 'button/link' suffix the AI tends
                # to add — these aren't disagreement, just phrasing.
                ai_on_clean = re.sub(
                    r"^the\s+|(?:\s+(?:button|link|menu\s*item|tab|control))$",
                    "", ai_on_lower).strip()
                if (tgt_lower and ai_on_clean
                        and tgt_lower not in ai_on_clean
                        and ai_on_clean not in tgt_lower):
                    logger.warning(
                        "REQ-521 ACTION_CLICK on/target mismatch round=%d "
                        "on=%r target_desc=%r — verdict may be hallucinated",
                        round_idx, ai_on_label[:60], target_desc[:60],
                    )
            verdict = _extract_verdict(reply_lower)

            step_lower = (step_text or "").lower()
            row_match = _label_overlap(ai_row, step_lower, step_text)
            # column match: 'n/a' or 'not_visible' are valid wildcards for
            # non-matrix UIs; otherwise apply the same lenient overlap.
            col_lower = (ai_col or "").lower()
            if col_lower in ("n/a", "not_visible", "not visible"):
                col_match = True
            else:
                col_match = _label_overlap(ai_col, step_lower, step_text)

            # REQ-428 honesty enforcement: if AI claims "confirm" but stated
            # column as 'not_visible', that's a logical contradiction. Coerce
            # to need_context so the backend's scroll-up macro can recover.
            # Catches "AI lies about visibility to avoid extra work" (the
            # sycophancy class).
            if verdict == "confirm" and ai_col and ai_col.lower() in (
                "not_visible", "not visible", "notvisible"
            ):
                logger.warning(
                    "REQ-428 round %d: AI issued confirm with column='%s' — "
                    "logical contradiction, forcing need_context",
                    round_idx, ai_col)
                verdict = "need_context"

            if verdict == "confirm":
                # REQ-521: the matrix row+col gate
                # below would silently reject ACTION_CLICK confirms because
                # the simple prompt doesn't emit row/column.  Decision lives
                # in _accept_confirm_verdict() so it's unit-testable.
                if _accept_confirm_verdict(step_intent, row_match, col_match):
                    if step_intent == "ACTION_CLICK":
                        # (target_desc or "")[:60]
                        # crashes on truthy non-string (a dict short-circuits
                        # the `or`, then [:60] TypeErrors). Mirror the
                        # str() coercion that fixed the telemetry line at
                        # ~line 1820 — this accept-log site was missed there.
                        logger.info(
                            "REQ-521 round %d: ACTION_CLICK confirm accepted "
                            "(on=%r target=%r)",
                            round_idx, str(ai_on_label or "")[:60],
                            str(target_desc)[:60] if target_desc else "")
                    else:
                        logger.info(
                            "REQ-421 round %d: confirm accepted (row=%r col=%r)",
                            round_idx, ai_row, ai_col)
                    return {"confirmed": True, "x": current_x, "y": current_y,
                            "image_width": cur_img_w, "image_height": cur_img_h,
                            "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                            "last_screenshot_b64": last_screenshot_b64}
                # REQ-421: AI confirmed but evidence doesn't substring-match
                # step_text. Reject and continue the loop (gives AI another
                # round to actually look). This is the case that catches the
                # 2026-05-23 Monthly-vs-Rarely off-by-one.
                logger.warning(
                    "REQ-421 round %d: REJECTED confirm — evidence mismatch "
                    "(ai_row=%r row_in_step=%s, ai_col=%r col_in_step=%s); "
                    "treating as adjust, retrying same position",
                    round_idx, ai_row, row_match, ai_col, col_match)
                # Continue loop with current coords; AI may correct itself
                # next round, or we exhaust MAX_CONFIRMATION_ROUNDS and
                # abort with confirmation_unverified.
                continue

            # REQ-428: need_context — AI admits it can't see the column
            # header. Backend macro: scroll up → extract headers → scroll
            # back → re-issue confirmation with extracted context injected
            # into the prompt. Step-local memory only.
            if verdict == "need_context":
                if extracted_context:
                    # Already provided context once; AI still saying it can't
                    # see → give up this round, continue loop (may exhaust to
                    # confirmation_unverified). Avoids infinite scroll-up.
                    logger.warning(
                        "REQ-428 round %d: AI still needs_context after "
                        "prior extraction — declining further scroll macros",
                        round_idx)
                    continue
                logger.info(
                    "REQ-428 round %d: need_context triggered, running "
                    "scroll-up macro", round_idx)
                # 1. Scroll up one viewport-height.
                await ws_send({"type": "scroll_viewport", "step": sub_step,
                               "direction": "up"})
                scr_up = await _wait_for_message(
                    "scroll_result", sub_step, ws_receive_queue,
                    timeout=5, run=run)
                if scr_up is None:
                    logger.warning("REQ-428 round %d: scroll-up timeout", round_idx)
                    continue
                # 2. Take screenshot of scrolled-up view (unique sub-step
                # to avoid colliding with the regular confirmation screenshot).
                ctx_step = sub_step + 500
                await ws_send({"type": "take_screenshot", "step": ctx_step})
                ctx_ss = await _wait_for_message(
                    "screenshot_result", ctx_step, ws_receive_queue,
                    timeout=15, run=run)
                ctx_ss = ctx_ss or {}
                ctx_b64 = ctx_ss.get("screenshot") or ""
                if not ctx_b64:
                    logger.warning("REQ-428 round %d: scroll-up screenshot empty", round_idx)
                else:
                    if "," in ctx_b64:
                        ctx_b64 = ctx_b64.split(",", 1)[1]
                    # 3. Ask AI to extract the column headers from the scrolled-
                    # up view. Lightweight vision call, terse response.
                    extract_messages = [
                        {"role": "system",
                         "content": "You are a header-extraction assistant. Reply terse."},
                        {"role": "user", "content": [
                            {"type": "text", "text": (
                                f"This image is a scrolled-up view of the matrix "
                                f"targeted by this test step:\n  {step_text}\n\n"
                                f"List the COLUMN HEADERS visible at the top of "
                                f"the matrix, in left-to-right order. Reply with "
                                f"ONE line, comma-separated, like:\n"
                                f"Daily, Weekly, Monthly, Rarely, Haven't even heard of\n\n"
                                f"If no matrix column headers are visible, reply "
                                f"with the single word: none"
                            )},
                            {"type": "image_url", "image_url": {
                                "url": f"data:image/png;base64,{ctx_b64}",
                                "detail": "high",
                            }},
                        ]},
                    ]
                    try:
                        # REQ-434: provider dispatch — REQ-428 context
                        # extraction (matrix header scroll-up macro) also
                        # runs on the configured agent provider/model.
                        extract_resp = await loop.run_in_executor(
                            None,
                            lambda: _provider_call_chat(
                                "agent", extract_messages,
                                max_completion_tokens=200, timeout=60,
                            ),
                        )
                        ext_reply = (extract_resp.json().get("choices", [{}])[0]
                                     .get("message", {}).get("content", "") or "").strip()
                        if ext_reply and ext_reply.lower() != "none":
                            # REQ-429: parse headers + find target index in
                            # step_text so AI jumps directly to target column.
                            headers = [h.strip() for h in ext_reply.split(",") if h.strip()]
                            target_idx = None
                            target_name = None
                            step_lower_for_match = (step_text or "").lower()
                            for i, h in enumerate(headers):
                                if h and h.lower() in step_lower_for_match:
                                    target_idx = i
                                    target_name = h
                                    break
                            if target_idx is not None:
                                indexed = ", ".join(
                                    f"{h}({i+1})" for i, h in enumerate(headers))
                                extracted_context = (
                                    f"TARGET COLUMN: '{target_name}' is column "
                                    f"{target_idx + 1} of {len(headers)}. "
                                    f"Columns from left to right with their "
                                    f"indices: {indexed}. Move the click "
                                    f"position so the marker lands in the "
                                    f"center of column {target_idx + 1} "
                                    f"('{target_name}'). Do NOT increment one "
                                    f"column at a time — jump directly to the "
                                    f"target column using its index and the "
                                    f"known column count."
                                )
                                logger.info(
                                    "REQ-429 round %d: target column '%s' = index %d of %d",
                                    round_idx, target_name, target_idx + 1, len(headers))
                            else:
                                # REQ-428 fallback: no recognizable target
                                # column name in step_text → just inject the
                                # header list.
                                extracted_context = (
                                    f"The columns of this matrix, in left-to-right "
                                    f"order, are: {ext_reply}"
                                )
                                logger.info(
                                    "REQ-428 round %d: extracted context (no target match) = %r",
                                    round_idx, extracted_context[:120])
                        else:
                            logger.warning(
                                "REQ-428 round %d: no headers extracted (reply=%r)",
                                round_idx, ext_reply[:80])
                    except Exception as exc:
                        logger.warning(
                            "REQ-428 round %d: header extraction failed: %s",
                            round_idx, exc)
                # 4. Scroll back down to restore original viewport position.
                await ws_send({"type": "scroll_viewport", "step": sub_step,
                               "direction": "down"})
                await _wait_for_message(
                    "scroll_result", sub_step, ws_receive_queue,
                    timeout=5, run=run)
                # 5. Continue to next round; new confirm_user will inject
                # extracted_context if it was populated.
                continue

            m = _ADJUST_RE.search(reply_lower)
            if m:
                new_x, new_y = int(m.group(1)), int(m.group(2))
                # Clamp to current image bounds.
                # Guard against cur_img_w == 0 (would produce a -1 upper
                # bound and silently push the click to (0,0)).
                if cur_img_w > 0:
                    new_x = max(0, min(new_x, cur_img_w - 1))
                if cur_img_h > 0:
                    new_y = max(0, min(new_y, cur_img_h - 1))
                current_x, current_y = new_x, new_y
                continue
            # Unparseable — give up.
            logger.warning("REQ-052 round %d: unparseable reply: %r", round_idx, reply[:60])
            return {"confirmed": False, "x": current_x, "y": current_y,
                    "image_width": cur_img_w, "image_height": cur_img_h,
                    "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                    "last_screenshot_b64": last_screenshot_b64}
        # Loop fell through (all rounds said adjust but none confirmed).
        return {"confirmed": False, "x": current_x, "y": current_y,
                "image_width": cur_img_w, "image_height": cur_img_h,
                "viewport_width": cur_vp_w, "viewport_height": cur_vp_h,
                "last_screenshot_b64": last_screenshot_b64}
    finally:
        # Cleanup guarantee: marker MUST come down on every exit path —
        # confirm, fail, exception, asyncio.CancelledError.
        # Use the original iteration (not sub_step) so the hide message
        # always matches; extension's marker-host is per-tab, not per-step.
        # REQ-467: include the generationId so a straggling hide can't tear
        # down a later step's marker.  None when no show ever succeeded —
        # extension treats missing generationId as "always hide" for back-
        # compat with older content.js versions.
        try:
            hide_msg = {"type": "hide_marker", "step": iteration}
            if last_marker_generation_id is not None:
                hide_msg["generationId"] = last_marker_generation_id
            await ws_send(hide_msg)
        except Exception:
            pass  # never let cleanup mask the real return value


async def _execute_tool(name, args, ws_send, ws_receive_queue, run, iteration,
                        image_width=None, image_height=None,
                        viewport_width=None, viewport_height=None,
                        viewport_dpr=None, plan_step_idx=None):
    """Execute a tool via the extension's CDP layer.

    REQ-048 + REQ-538: agent emits coords in image-pixel space (screenshot
    pixels). _to_css converts to CSS-pixel space for CDP Input.dispatchMouseEvent.
    REQ-538 removed the prior `_translate` silent-fallback flag — production
    paths MUST supply all 4 viewport dims; missing dims now fail-loud rather
    than send raw image-pixel coords to a CDP endpoint expecting CSS pixels
    (root cause of the 2026-05-31 off-target click regression on DPR≠1
    machines).
    """

    def _require_dims(reason: str) -> None:
        """REQ-538: fail-loud when production tools are called without full
        viewport dims. The old `_translate` flag silently fell back to raw
        image-pixel coords which on DPR=2 screens click at 2× the intended
        location."""
        missing = [n for n, v in [
            ("image_width", image_width), ("image_height", image_height),
            ("viewport_width", viewport_width), ("viewport_height", viewport_height),
        ] if not v or v <= 0]
        if missing:
            raise RuntimeError(
                f"REQ-538: _execute_tool({reason}) missing viewport dims {missing}. "
                f"Cannot transform coords from image-pixel to CSS-pixel space."
            )

    def _coord_trace(tool: str, ai_x: int, ai_y: int, css_x: int, css_y: int) -> None:
        """REQ-538: per-click + per-marker telemetry log so coord divergence
        on ANY user's machine is visible in Cloud Logging without needing
        env-gated debug mode. The cost of a few extra log lines is zero
        compared to flying blind on the next cross-machine bug report.

        Schema: ai=(x,y) css=(x,y) img=WxH vp=WxH dpr=N visual_scale=N
        visual_scale comes from window.visualViewport.scale when the page
        is pinch-zoomed. NOT currently plumbed from the extension —
        emits 'unknown' rather than a synthetic value (REQ-538:
        never log false data). REQ-539 plumbs the real
        scale from extension/background.js _readViewportMetrics.
        """
        logger.info(
            "COORD_TRACE %s step=%s ai=(%s,%s) css=(%s,%s) img=%sx%s vp=%sx%s dpr=%s visual_scale=%s",
            tool, iteration, ai_x, ai_y, css_x, css_y,
            image_width, image_height, viewport_width, viewport_height,
            viewport_dpr, "unknown",  # REQ-539 will plumb actual visualViewport.scale
        )

    if name == "skip":
        # REQ-551: the ACT model asserts the step's target is ALREADY in the required
        # state — there is nothing to do. Non-mutating no-op; the VERIFY phase then
        # confirms the end-state on a fresh screenshot (catches a wrong skip).
        return "done"

    if name == "click":
        # NOTE: click ALWAYS has x,y in the schema (both required), so
        # we don't need `is not None` here — JSON-schema validation
        # guarantees they're present. We use `args.get(..., 0)` only
        # as a defensive default if the model returns a malformed call.
        ai_x, ai_y = args.get("x", 0), args.get("y", 0)
        _require_dims("click")
        # REQ-466 log-only anomaly check. plan_step_idx is the human-facing
        # step number (the global iteration counter is WS-keying noise).
        _check_coord_space_anomaly(
            ai_x, ai_y, image_width, image_height,
            viewport_width, viewport_height,
            step_idx=plan_step_idx if plan_step_idx is not None else iteration,
            dpr=viewport_dpr,
        )
        x, y = _to_css(ai_x, ai_y, image_width, image_height,
                       viewport_width, viewport_height)
        _coord_trace("click", ai_x, ai_y, x, y)
        await ws_send({"type": "click_at", "step": iteration, "x": x, "y": y})
        result = await _wait_for_message(
            "action_result", iteration, ws_receive_queue, timeout=10, run=run)
        await asyncio.sleep(0.5)
        # REQ-557: show a LIVE marker at the click point so a human watching the run sees exactly
        # where every click landed — including the grid/generic/refine path (which REQ-544 had left
        # evidence-only). NO hide is sent: content.js unconditionally clears any marker at the start
        # of the NEXT take_screenshot, so the model's screenshots stay marker-free (REQ-557 invariant)
        # and the persisting-reticle failure mode cannot recur. Drain the marker_result so the ack
        # never lingers in the queue; never let a marker hiccup affect the click status.
        try:
            # _build_show_marker_msg(sub_step, css_x, css_y, step_intent, round_idx): step_intent is
            # unused (REQ-518), round_idx 0 selects the v0 marker (red ring + crosshair).
            await ws_send(_build_show_marker_msg(iteration, x, y, "", 0))
            # `iteration` is a unique monotonic counter, so this only ever drains THIS click's ack
            # (never a prior step's) — no cross-iteration stale consumption. Short 1s
            # timeout: the ack normally returns in <100ms; bound the wasted wait to ~1s
            # (not 3s) if the extension never acks (page transition / ws drop).
            _mk = await _wait_for_message("marker_result", iteration, ws_receive_queue,
                                          timeout=1, run=run)
            if _mk is None:
                # Surface a missing ack at WARNING, not silently — a systemic marker
                # failure would otherwise be invisible and defeat this visibility feature.
                logger.warning("REQ-557 iter %d: live-marker ack missing (extension may not have "
                               "rendered the marker)", iteration)
            # Hold the marker on screen long enough for a human to see it before the next
            # capture (e.g. the VERIFY screenshot) unconditionally clears it.
            if _LIVE_MARKER_DWELL_S > 0:
                await asyncio.sleep(_LIVE_MARKER_DWELL_S)
        except asyncio.CancelledError:
            # NEVER swallow cancellation in async code — re-raise so run abort / shutdown
            # propagates cleanly. Only genuine marker errors are downgraded to non-fatal below.
            raise
        except Exception as exc:
            # Non-fatal (never affect the click status) but LOUD: a marker failure is a
            # real signal, not debug noise.
            logger.warning("REQ-557 iter %d: live-marker send failed (non-fatal): %s", iteration, exc)
        status = result.get("data", {}).get("status", "unknown") if result else "timeout"
        return status

    if name == "type_text":
        text = args.get("text", "")
        # REQ-033: x,y are optional — when provided, extension clicks then types
        # in one atomic action; when omitted (or 0), types at current focus.
        # Per the REQ-033 contract, 0 is the sentinel for "no coord, focus only"
        # — so a `0` value here is NOT a literal coordinate. We intentionally
        # use truthiness (not `is not None`) to preserve that contract.
        ai_x = args.get("x", 0) or 0
        ai_y = args.get("y", 0) or 0
        if ai_x and ai_y:
            # Real coord: REQ-538 fail-loud + unified _to_css; no silent fallback.
            _require_dims("type_text")
            x, y = _to_css(ai_x, ai_y, image_width, image_height,
                           viewport_width, viewport_height)
            _coord_trace("type_text", ai_x, ai_y, x, y)
        else:
            # Sentinel "type at current focus" — no coord transform.
            x, y = ai_x, ai_y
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
        # REQ-475: the cascade in content.js + background.js may take up to
        # ~1.5s (Step 1 settle 300ms + Step 2 settle 300ms + Step 3 CDP wheel
        # dispatch + 300ms settle).  The old 5s timeout was sized for the old
        # single-step scroll; bump to 10s with margin.
        direction = args.get("direction", "down")
        await ws_send({"type": "scroll_viewport", "step": iteration,
                       "direction": direction})
        result = await _wait_for_message(
            "scroll_result", iteration, ws_receive_queue, timeout=10, run=run)
        return _summarize_scroll_result(result, direction)

    if name == "wait":
        seconds = min(args.get("seconds", 3), 10)
        await asyncio.sleep(seconds)
        return f"waited {seconds}s"

    # REQ-528 (2026-05-31): get_focused_element execution branch removed —
    # the tool is no longer registered (see TOOLS top of file). REQ-037's
    # DOM-ground-truth path is replaced by vision-only inference per
    # REQ-529 architectural rule.

    if name in ("done", "stuck"):
        return name

    return f"unknown tool: {name}"
