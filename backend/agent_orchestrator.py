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
import time
from io import BytesIO

from backend.orchestrator import (
    ExecutionRun, RunStatus, StepResult, StepStatus,
    active_runs, _wait_for_message,
)
from backend.step_patterns import (
    is_click_on_input as _is_click_on_input,
    is_type_step as _is_type_step,
    merge_click_type_pairs,
)
# REQ-559: route the agent's two model calls through the ColdVault Platform
# (products NEVER call provider APIs directly).
# call_chat returns a raw requests.Response, so the OpenAI-wire response parsing
# below (status_code / raise_for_status / .json()) is unchanged. Provider + model
# are chosen by AGENT_PROVIDER / AGENT_MODEL env (platform → anthropic-opus).
from backend.inference_provider import call_chat as _provider_call_chat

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


# REQ-559: provider + key are owned by inference_provider/call_chat (REQ-434/541).
# AGENT_MODEL here is only a fallback label for consumption logging; the live
# model is resolved by call_chat from AGENT_PROVIDER/AGENT_MODEL env.
AGENT_MODEL = os.getenv("AGENT_MODEL", "anthropic-opus")
MAX_ITERATIONS = 50

# REQ-560: cap the long edge of the screenshot SENT TO THE MODEL. High-resolution
# (e.g. 2056x2226 Retina) screenshots make small targets unresolvable for the VLM;
# downscaling to a moderate resolution is the highest-impact precision lever. 0 disables.
try:
    SCREENSHOT_MAX_EDGE = int(os.getenv("SCREENSHOT_MAX_EDGE", "1280"))
except ValueError:
    logger.warning("REQ-560: invalid SCREENSHOT_MAX_EDGE=%r; defaulting to 1280",
                   os.getenv("SCREENSHOT_MAX_EDGE"))
    SCREENSHOT_MAX_EDGE = 1280

logger.info("REQ-560: SCREENSHOT_MAX_EDGE=%d (0=disabled)", SCREENSHOT_MAX_EDGE)

# REQ-562: seconds to hold the user-facing pointer BEFORE dispatching the click, so a
# watching human sees where the agent is about to act. 0 = no dwell (fast/headless).
try:
    POINTER_DWELL_S = max(0.0, float(os.getenv("POINTER_DWELL_S", "0.5")))
except ValueError:
    logger.warning("REQ-562: invalid POINTER_DWELL_S=%r; defaulting to 0.5",
                   os.getenv("POINTER_DWELL_S"))
    POINTER_DWELL_S = 0.5

logger.info("REQ-562: POINTER_DWELL_S=%.2fs (0=fast/headless)", POINTER_DWELL_S)

# REQ-570: post-scroll frame-stability gate (SUPERSEDES the REQ-566 flat 1s sleep). After a scroll we capture repeatedly until two consecutive
# downscaled frames are BYTE-IDENTICAL (the page has stopped moving), then act on that
# frame. SCROLL_STABLE_MAX_FRAMES bounds it so an animated page (blinking cursor) can't
# hang — it returns the last frame at the cap. SCROLL_STABLE_INTERVAL_S is the gap between
# probe captures. Env-overridable + ValueError-guarded.
try:
    SCROLL_STABLE_MAX_FRAMES = max(1, int(os.getenv("AGENT_SCROLL_STABLE_MAX_FRAMES", "8")))
except ValueError:
    logger.warning("REQ-570: invalid AGENT_SCROLL_STABLE_MAX_FRAMES=%r; defaulting to 8",
                   os.getenv("AGENT_SCROLL_STABLE_MAX_FRAMES"))
    SCROLL_STABLE_MAX_FRAMES = 8

try:
    SCROLL_STABLE_INTERVAL_S = max(0.0, float(os.getenv("AGENT_SCROLL_STABLE_INTERVAL_S", "0.2")))
except ValueError:
    logger.warning("REQ-570: invalid AGENT_SCROLL_STABLE_INTERVAL_S=%r; defaulting to 0.2",
                   os.getenv("AGENT_SCROLL_STABLE_INTERVAL_S"))
    SCROLL_STABLE_INTERVAL_S = 0.2

logger.info("REQ-570: frame-stability gate max_frames=%d interval=%.2fs",
            SCROLL_STABLE_MAX_FRAMES, SCROLL_STABLE_INTERVAL_S)

# REQ-575: the frame-stability gate must tolerate TINY diffs (a blinking text cursor, a
# caret, a 1px spinner) instead of requiring EXACT pixel equality — otherwise a text field
# never settles and the gate burns its full frame cap (~13s) on every scroll near an input
# (run 41213e76 step 11). Two frames count as "settled" when the FRACTION of pixels whose
# intensity changed by more than FRAME_DIFF_INTENSITY (0-255) is <= FRAME_DIFF_FRACTION_TOL.
# A blinking cursor is a handful of pixels (<0.01% of a 958x854 frame); a real scroll/reflow
# changes a large fraction, so it still keeps capturing until the page truly stops.
try:
    FRAME_DIFF_INTENSITY = min(255, max(0, int(os.getenv("AGENT_FRAME_DIFF_INTENSITY", "16"))))
except ValueError:
    logger.warning("REQ-575: invalid AGENT_FRAME_DIFF_INTENSITY=%r; defaulting to 16",
                   os.getenv("AGENT_FRAME_DIFF_INTENSITY"))
    FRAME_DIFF_INTENSITY = 16

try:
    FRAME_DIFF_FRACTION_TOL = min(1.0, max(0.0, float(os.getenv("AGENT_FRAME_DIFF_FRACTION_TOL", "0.002"))))
except ValueError:
    logger.warning("REQ-575: invalid AGENT_FRAME_DIFF_FRACTION_TOL=%r; defaulting to 0.002",
                   os.getenv("AGENT_FRAME_DIFF_FRACTION_TOL"))
    FRAME_DIFF_FRACTION_TOL = 0.002

logger.info("REQ-575: frame-diff tolerance intensity=%d fraction<=%.4f",
            FRAME_DIFF_INTENSITY, FRAME_DIFF_FRACTION_TOL)

# REQ-578: how many times to RE-REQUEST a screenshot that times out before giving up. A
# transient WS drop can lose the in-flight frame; the extension reconnects in ~3s and resends,
# but the backend must also re-ask so the reconnected extension can fulfill it instead of the
# run aborting on one lost frame. 3 attempts x 15s = up to 45s tolerance.
try:
    CAPTURE_RETRIES = max(1, int(os.getenv("AGENT_CAPTURE_RETRIES", "3")))
except ValueError:
    logger.warning("REQ-578: invalid AGENT_CAPTURE_RETRIES=%r; defaulting to 3",
                   os.getenv("AGENT_CAPTURE_RETRIES"))
    CAPTURE_RETRIES = 3

logger.info("REQ-578: capture re-request attempts=%d", CAPTURE_RETRIES)

# REQ-579: retry the model API call on TRANSIENT errors (5xx / timeout / connection drop)
# instead of aborting the whole run on the first blip. A single OpenAI 500 used to kill a
# 32-step run (run 79519592, step 9). Non-transient (4xx) still fails fast.
try:
    AI_CALL_MAX_RETRIES = max(0, int(os.getenv("AGENT_AI_CALL_MAX_RETRIES", "3")))
except ValueError:
    logger.warning("REQ-579: invalid AGENT_AI_CALL_MAX_RETRIES=%r; defaulting to 3",
                   os.getenv("AGENT_AI_CALL_MAX_RETRIES"))
    AI_CALL_MAX_RETRIES = 3
try:
    AI_CALL_RETRY_BASE_S = max(0.0, float(os.getenv("AGENT_AI_CALL_RETRY_BASE_S", "2")))
except ValueError:
    logger.warning("REQ-579: invalid AGENT_AI_CALL_RETRY_BASE_S=%r; defaulting to 2.0",
                   os.getenv("AGENT_AI_CALL_RETRY_BASE_S"))
    AI_CALL_RETRY_BASE_S = 2.0

logger.info("REQ-579: AI-call transient-retry attempts=%d base=%.1fs",
            AI_CALL_MAX_RETRIES, AI_CALL_RETRY_BASE_S)


def _is_transient_ai_error(exc):
    """REQ-579: True if the model-API error is worth retrying — HTTP 5xx, HTTP 429 (rate
    limit — the canonical transient error), or a network-layer timeout / connection drop.
    Other 4xx (auth, bad request, content policy) and parse errors are NOT transient (retrying
    can't help) → fail fast. Duck-typed (status code + exception class name) so we don't
    hard-depend on the requests / urllib3 exception classes here."""
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        return status >= 500 or status == 429
    name = type(exc).__name__.lower()
    return any(k in name for k in ("timeout", "connection", "connectionreset", "protocolerror"))


async def _call_ai_with_retries(call_fn, run, step_idx):
    """REQ-579: invoke `call_fn` (a sync provider call that returns parsed JSON or raises) with
    bounded retries on TRANSIENT errors (see `_is_transient_ai_error`). Returns a tuple:
      (data, None)  on success,
      (None, None)  if the run was aborted by the user (before a call or during backoff),
      (None, exc)   on a non-transient error or after the retries are exhausted.
    The backoff is interruptible so a user stop is honored without sitting out the full wait."""
    last_exc = None
    for _ai_try in range(AI_CALL_MAX_RETRIES + 1):
        if run.abort_requested:
            return None, None
        try:
            return await asyncio.to_thread(call_fn), None
        except Exception as exc:
            last_exc = exc
            if not (_is_transient_ai_error(exc) and _ai_try < AI_CALL_MAX_RETRIES):
                return None, exc  # non-transient, or retries exhausted
            delay = AI_CALL_RETRY_BASE_S * (2 ** _ai_try)
            logger.warning(
                "Step %d AI call transient error (try %d of up to %d): %s — retrying in %.1fs",
                step_idx + 1, _ai_try + 1, AI_CALL_MAX_RETRIES + 1, exc, delay)
            waited = 0.0
            while waited < delay and not run.abort_requested:
                chunk = min(0.25, delay - waited)
                await asyncio.sleep(chunk)
                waited += chunk  # REQ-579: advance by the ACTUAL slept chunk (no drift)
    # Defensive: every loop iteration returns above (the last iteration always hits the
    # non-transient/exhausted branch), so this is unreachable — kept only to guarantee the
    # function never falls off the end and returns a non-tuple if the loop body is ever edited.
    return None, last_exc


def _frames_match(b64_a, b64_b) -> bool:
    """REQ-575: True if two downscaled frames are the same UP TO a small pixel-fraction
    tolerance, so a blinking cursor / tiny animation doesn't prevent the gate from settling.
    Fast path: exact byte-equal b64 -> identical. Otherwise decode both to grayscale, diff
    them, and treat as settled when the fraction of pixels changing by > FRAME_DIFF_INTENSITY
    is <= FRAME_DIFF_FRACTION_TOL. Graceful: on any PIL failure, fall back to exact equality
    (the pre-REQ-575 behavior — never settle on a real difference)."""
    if not b64_a or not b64_b:
        return False
    if b64_a == b64_b:
        return True
    try:
        from PIL import Image, ImageChops
        ia = Image.open(BytesIO(base64.b64decode(b64_a))).convert("L")
        ib = Image.open(BytesIO(base64.b64decode(b64_b))).convert("L")
        if ia.size != ib.size:
            return False  # size changed -> definitely not settled
        diff = ImageChops.difference(ia, ib)
        # Threshold per-pixel: 255 where the intensity moved more than FRAME_DIFF_INTENSITY.
        mask = diff.point(lambda p: 255 if p > FRAME_DIFF_INTENSITY else 0)
        changed = mask.histogram()[255]
        total = ia.size[0] * ia.size[1]
        return total > 0 and (changed / total) <= FRAME_DIFF_FRACTION_TOL
    except (ValueError, OSError, SyntaxError) as exc:
        # Expected decode/parse failures (bad base64 -> binascii.Error<:ValueError; PIL
        # UnidentifiedImageError<:OSError). Fall back to exact equality. A programming error
        # (NameError/AttributeError) is NOT caught here — it must surface loudly in tests.
        logger.warning("REQ-575: frame-diff failed (%r); falling back to exact equality", exc)
        return b64_a == b64_b


def _downscale_for_model(png_bytes, max_edge=None):
    """REQ-560: shrink a screenshot so its long edge <= max_edge (default
    SCREENSHOT_MAX_EDGE; 0 disables). Aspect-preserving, NEVER upscales. Returns
    (png_bytes, width, height). Graceful: returns the original bytes on any failure
    (dims (0,0) signals an unparseable image so the caller can fall back to viewport)."""
    cap_edge = SCREENSHOT_MAX_EDGE if max_edge is None else max_edge
    try:
        w0, h0 = _png_dimensions(png_bytes)
    except Exception:
        return png_bytes, 0, 0
    if cap_edge <= 0 or max(w0, h0) <= cap_edge:
        # REQ-560 #6: log the resolution even on passthrough so the active size is visible.
        logger.debug("REQ-560 no downscale: %dx%d (cap=%d)", w0, h0, cap_edge)
        return png_bytes, w0, h0  # disabled or already within cap — never upscale
    try:
        from PIL import Image
        scale = cap_edge / max(w0, h0)
        nw, nh = max(1, round(w0 * scale)), max(1, round(h0 * scale))
        img = Image.open(BytesIO(png_bytes)).convert("RGB").resize((nw, nh), Image.LANCZOS)
        out = BytesIO()
        img.save(out, format="PNG")
        logger.info("REQ-560 downscaled screenshot %dx%d -> %dx%d (max_edge=%d)",
                    w0, h0, nw, nh, cap_edge)
        return out.getvalue(), nw, nh
    except Exception as exc:
        logger.warning("REQ-560 downscale failed (%s); sending full-res %dx%d", exc, w0, h0)
        return png_bytes, w0, h0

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
}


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
]
# REQ-559: get_focused_element (DOM query) removed. It existed in 5e6f8f0 but the
# extension dropped the query_focused_element handler per REQ-528 (vision-only),
# so the tool would send a message nothing answers and the orchestrator would hang
# waiting for query_focused_element_result. Vision-only: 7-tool loop only.

# REQ-561: system prompt for the accumulating tool-calling loop. The conversation
# now carries every screenshot the model's tool calls produced (as image blocks),
# so the prompt teaches the model to USE that visual history: remember off-screen
# info it scrolled past, apply the scroll-physics rules, and act on the latest view.
AGENT_SYSTEM = """You are a vision UI test agent. You complete ONE step by calling tools. After each tool call you receive a NEW screenshot showing the result, and you keep acting until the step is done.

DIRTY ENVIRONMENT: The page may contain content from previous sessions — ignore it. Only do what THIS step says. The effects of your OWN actions this step are not dirty; they are your results.

CURRENT STEP:
{step_text}

WHAT YOU DID IN PREVIOUS STEPS (for context):
{history}

HOW THIS CONVERSATION WORKS:
- Each screenshot is labeled with a screenshot_id, its pixel size (viewport=W x H), and scroll_offset.
- Older screenshots in this conversation are MEMORY — use them to remember things that have scrolled out of view (e.g. a table column header you scrolled up to read).
- CURRENT-VIEW AUTHORITY: every coordinate you emit MUST target an element visible in the LATEST screenshot. Never click something only visible in an older screenshot — scroll it back into view first.
- SCROLL PHYSICS: vertical scroll preserves X-coordinates; horizontal scroll preserves Y-coordinates. So an X you read for a column in one screenshot stays valid for any row after a vertical scroll.

FINDING OFF-SCREEN INFO (important):
- If you need information that isn't on screen (e.g. the column header for a row far down a matrix), scroll to read it, then scroll back to your target. The earlier screenshot stays in this conversation, so remember the coordinate you need (e.g. the "Rarely" column's X) and apply it to the current row in the latest screenshot.

RULES:
- Execute THIS STEP only. Type the EXACT text specified; do NOT substitute.
- To type into an input field, call type_text(x, y, text) ONCE (clicks at x,y to focus then types atomically). Do NOT call click() first.
- If the page is loading, use wait(). If you can't find an element, scroll to it.
- SCROLL DISCIPLINE: don't scroll back and forth WITHOUT a purpose. Aimless up/down/up/down thrashing wastes your attempts — if your target is near an edge or just out of view, scroll ONCE in the needed direction to bring it fully into view, then act. (Scrolling up to READ something off-screen — e.g. a table's column header — and then back down to act on the right row IS purposeful and encouraged; this rule is against pointless oscillation, NOT against gathering off-screen information.)
- ANCHORING (how to find a hard-to-locate target): don't just guess at coordinates. Find a recognizable LANDMARK you CAN see — the question/label the step names, or a known neighbour — and locate your target RELATIVE to it (a question's answer field is directly below that question). If the step says the target comes "after X and before Y", use X and Y as anchors. If you can see Y (the element that should come AFTER your target) but not the target, you've likely scrolled TOO FAR — scroll back up, re-anchor on X (the element BEFORE the target), and move from X to the target. When unsure, anchor on the previous known element and step forward to find the next one.
- After a click, judge success from the LATEST screenshot's STATE (e.g. the checkbox is now checked). If the target did not change, your click missed — click again with corrected coordinates (a real correction toward the target, not a 1-2 pixel nudge); do NOT re-click the same spot.
- REQ-044 (state-change check): for checkboxes/radios/toggles/stars, only call done(result="pass") if the LATEST screenshot shows the visible state change at the click location (checkmark inside the box / filled-highlighted dot / color change / highlighted star). The tool result only confirms the click was dispatched, NOT that it landed. If the control still looks unchanged, the click MISSED — retry the click aiming nearer the control's CENTER, or done(result="fail") after reasonable retries.
- REQ-569 (recover a missed select — and NEVER false-pass it): if the checkbox/radio/star is NOT visibly set in the latest screenshot, your click MISSED — RE-AIM and retry 2–3 times before any fail, exactly like a missed type. Aim squarely at the CENTER of the control (the middle of the star / the box / the radio circle), a real distance from your previous spot — look again and re-locate the control, don't re-click the same pixel. NEVER call done(result="pass") for a select-control step unless the set state (checkmark / filled-highlighted dot / highlighted star) is VISIBLE in the latest screenshot: not because the click was dispatched, not because you "clicked it", and — critically — NEVER because you ran out of attempts or were scrolling back and forth. Running low on attempts or unable to position the control means done(result="fail"), NOT pass. A gate marked passed that did not visibly happen is the worst possible outcome.
- REQ-563 (typed-text check): for a type_text step, only call done(result="pass") if the EXACT typed text is VISIBLY PRESENT in the target field in the LATEST screenshot (the field now shows your text, not its empty placeholder). type_text clicks (x,y) to focus then types — if you aimed at the wrong spot the field stays EMPTY and the keystrokes go nowhere (or toggle the wrong control). An unchanged/empty field means the type MISSED. NEVER report a type as passed without seeing the text in the field. (For a masked/password field where characters are hidden, treat the field showing masked dots / no longer empty as the visible confirmation.)
- RECOVER from a missed type — DO NOT give up after one attempt. A first miss usually means you mis-located the field, not that it's impossible. Before ever calling done(result="fail") on a type step, RE-AIM and retry at least 2–3 times, each at a CLEARLY DIFFERENT position: look again and aim at the element that ACCEPTS TEXT (the input box/line itself), not its label or a neighboring control. (Example: a Google-Forms "Your answer" field is a thin underline directly beneath its question text and is often HIGHER on the page than a first guess — trace from the exact question wording down to the next underline.) Move your aim a real distance toward the correct field each retry — do NOT re-click the same spot. Only after several genuinely re-aimed attempts still leave the field empty may you call done(result="fail").
- VERIFY THE OUTCOME (REQ-565): call done(result="pass") ONLY when the step's stated Expected outcome is actually VISIBLE in the page — never just because you dispatched an action (a tool result confirms the action was sent, NOT that it took effect). If the Expected outcome covers MORE than the current view (e.g. "the form is cleared / reset to empty", or several rows/sections), SCROLL through the form / scrollable area and CONFIRM the whole outcome before passing — e.g. for a Clear/Reset step, scroll the form and verify NO filled checkboxes, selected radios, or entered text remain ANYWHERE; a closed dialog is NOT proof the form cleared. If you cannot confirm the Expected outcome, retry or done(result="fail") — never pass on a dispatched action alone, and never on the current viewport alone when the outcome spans more of the page.
- When the step's goal is verified visible in the latest screenshot (per the outcome check above), call done(result="pass", summary="what happened").
- If the step failed or can't be done, call done(result="fail", summary="what went wrong"). If you tried and cannot proceed, call stuck(reason="...").

COORDINATES (REQ-048): emit click/type coordinates IN THE LATEST SCREENSHOT'S PIXEL SPACE (the size in its label) — not CSS or browser-viewport pixels; the backend converts. Aim for the CENTER of the target element."""

# REQ-561: per-step loop bound. The conversation is reset at the start of each step
# (context reset on step boundary) and capped at this many tool-call iterations, which
# bounds the retained image history WITHOUT ever dropping an earlier in-step screenshot
# (e.g. a scrolled-up header) mid-step — that naive oldest-first drop would recreate the
# very bug REQ-561 fixes. Steps need only a handful of actions (scroll/scroll/click/done).
MAX_STEP_ITERS = int(os.getenv("AGENT_MAX_STEP_ITERS", "18"))


def _screenshot_label(ss_id: int, cap: dict, what: str) -> str:
    """REQ-561 #2: text metadata accompanying each screenshot image block so the
    model can keep coordinate planes straight across frames (id + size + scroll)."""
    # REQ-561: neutral per-frame label — do NOT claim "LATEST view" here,
    # because this label persists in history and would be contradictory on older
    # frames. The system prompt's current-view-authority rule designates the latest.
    return (
        f"Screenshot #{ss_id} ({what}). screenshot_id={ss_id}, "
        f"viewport={cap['image_width']}x{cap['image_height']}px, "
        f"scroll_offset=(x={cap.get('scroll_x')}, y={cap.get('scroll_y')}). "
        f"Coordinates measured on THIS frame are in this image's pixel space."
    )


async def _capture_screenshot(ws_send, ws_receive_queue, run, step_num, keep_marker=False):
    """REQ-561: take one screenshot and return its bytes-b64 + image/viewport dims
    + scroll offset, or None on timeout / no-active-tab. Shared by the initial
    capture and the per-action result capture in the accumulating loop.
    REQ-562: keep_marker=True leaves the click-position marker visible in the capture
    (the extension otherwise clears it on take_screenshot, REQ-557).
    REQ-578: RE-REQUEST on timeout (up to CAPTURE_RETRIES). A transient WS drop can lose the
    in-flight frame; the extension reconnects in ~3s and resends, but the backend must also
    not abort on the first miss — re-asking lets the reconnected extension fulfill it instead
    of stalling the run (run f07f223b aborted at step 37 on a single lost frame)."""
    ss = None
    _retries = max(1, CAPTURE_RETRIES)
    for attempt in range(_retries):
        await ws_send({"type": "take_screenshot", "step": step_num, "keep_marker": keep_marker})
        ss = await _wait_for_message(
            "screenshot_result", step_num, ws_receive_queue, timeout=15, run=run)
        if ss is not None:
            break
        if run is not None and getattr(run, "abort_requested", False):
            break
        if attempt < _retries - 1:   # only when another attempt is actually coming
            logger.warning("REQ-578: screenshot step=%s timed out (attempt %d/%d) — re-requesting",
                           step_num, attempt + 1, _retries)
    if ss is None:
        logger.warning("REQ-567 CAPTURE_EMPTY step=%s reason=no_screenshot_result", step_num)
        return None
    ss = ss or {}
    b64 = ss.get("screenshot") or ""
    if not b64:
        logger.warning("REQ-567 CAPTURE_EMPTY step=%s reason=empty_b64", step_num)
        return None
    if "," in b64:
        b64 = b64.split(",", 1)[1]
    vp = ss.get("viewport", {}) or {}
    vw = vp.get("width", 1024)
    vh = vp.get("height", 768)
    sx = vp.get("scrollX", vp.get("scrollLeft"))
    sy = vp.get("scrollY", vp.get("scrollTop"))
    dpr = vp.get("devicePixelRatio")
    # REQ-560: downscale the model-facing copy to a moderate resolution so small
    # targets are resolvable; coords come back in THIS (downscaled) image space and
    # _to_css maps them with the downscaled dims + the real CSS viewport.
    raw_w = raw_h = None
    try:
        raw_bytes = base64.b64decode(b64)
        raw_w, raw_h = _png_dimensions(raw_bytes)
        ds_bytes, iw, ih = _downscale_for_model(raw_bytes)
        if not iw or not ih:        # unparseable PNG
            iw, ih = vw, vh
        else:
            b64 = base64.b64encode(ds_bytes).decode("ascii")
    except Exception as exc:
        # REQ-567: a parse/downscale failure must be OBSERVABLE (not a silent raw=NonexNone) —
        # the whole point of this telemetry is diagnosing capture/coord problems per machine.
        logger.warning("REQ-567 capture parse/downscale failed at step %s: %r", step_num, exc)
        iw, ih = vw, vh
    # REQ-567: CAPTURE_TRACE — the raw/downscaled/viewport dims + dpr in one line so we can
    # diagnose coord drift per machine (DPR/zoom/aspect mismatch) WITHOUT the evicting
    # evidence store. raw should be ~ vp*dpr; if raw_h/vh != raw_w/vw the capture aspect is
    # skewed and _to_css will land Y (or X) off. Logs survive run eviction (Cloud Logging).
    logger.info(
        "REQ-567 CAPTURE_TRACE step=%s raw=%sx%s downscaled=%sx%s vp(css)=%sx%s dpr=%s scroll=(%s,%s)",
        step_num, raw_w, raw_h, iw, ih, vw, vh, dpr, sx, sy)
    return {
        "b64": b64, "image_width": iw, "image_height": ih,
        "viewport_width": vw, "viewport_height": vh,
        "viewport_dpr": dpr, "scroll_x": sx, "scroll_y": sy,
        "at": time.time(),  # REQ-573 (amended 2026-11-07): the capture time goes into the evidence
    }


async def _capture_stable_screenshot(ws_send, ws_receive_queue, run, step_num):
    """REQ-570: capture repeatedly until the page is PIXEL-STABLE — two consecutive
    downscaled frames match — then return that frame. The authoritative "the scroll/animation
    is over" signal (2026-06-08), replacing the REQ-566 flat post-scroll sleep: no
    reliance on a time estimate, it waits exactly as long as the page is still moving and no
    longer. REQ-575: "match" tolerates a TINY diff (blinking text cursor / caret) via
    _frames_match instead of exact byte equality, so a text-field step settles in ~2 frames
    instead of burning the whole cap. Bounded by SCROLL_STABLE_MAX_FRAMES so an
    inherently-animated page can't hang — it returns the last frame at the cap."""
    prev_b64 = None
    cap = None
    for i in range(SCROLL_STABLE_MAX_FRAMES):
        cap = await _capture_screenshot(ws_send, ws_receive_queue, run, step_num)
        if cap is None:
            return None
        if _frames_match(cap["b64"], prev_b64):
            logger.info("REQ-570/575: frame-stable after %d frame(s) at step %s", i + 1, step_num)
            return cap
        prev_b64 = cap["b64"]
        # Don't sleep after the LAST probe — we're about to return the capped frame anyway.
        if SCROLL_STABLE_INTERVAL_S > 0 and i < SCROLL_STABLE_MAX_FRAMES - 1:
            await asyncio.sleep(SCROLL_STABLE_INTERVAL_S)
    logger.info("REQ-570: frame-stability cap (%d) reached at step %s; using last frame",
                SCROLL_STABLE_MAX_FRAMES, step_num)
    return cap


def _image_user_msg(ss_id: int, cap: dict, what: str) -> dict:
    """REQ-561: a user turn carrying the screenshot image block + its metadata label."""
    return {"role": "user", "content": [
        {"type": "text", "text": _screenshot_label(ss_id, cap, what)},
        {"type": "image_url", "image_url": {
            "url": f"data:image/png;base64,{cap['b64']}", "detail": "high"}},
    ]}


_MAX_ARG_VALUE_LEN = 200  # cap per-arg-value length in prompt to bound bloat


def _truncate(value, limit=_MAX_ARG_VALUE_LEN):
    """Truncate a repr'd value to limit chars, appending an ellipsis marker."""
    s = repr(value)
    if len(s) <= limit:
        return s
    return s[:limit] + "…(truncated)"


# REQ-034: merge_click_type_pairs / _is_click_on_input / _is_type_step are
# imported from backend.step_patterns (single source of truth, shared with
# compiler.py).


async def agent_execute_run(run: ExecutionRun, ws_send, ws_receive_queue,
                            on_step_complete=None):
    """Single-step injection: orchestrator feeds agent ONE step at a time."""
    # REQ-559: key validation is delegated to call_chat, which raises a loud
    # RuntimeError if the configured provider's key env var is unset (REQ-434,
    # "No Silent Defaults"). No provider-specific guard here — that would
    # duplicate inference_provider's registry and drift.

    run.status = RunStatus.RUNNING
    run.started_at = time.time()
    run._step_started_at = run.started_at  # REQ-576: defined before the loop so abort/padding
    # paths (which call _record_step outside a step iteration) never read an unset attribute.
    run.abort_requested = getattr(run, "revoked", False)  # REQ-612: a visitor who left does not start again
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
    shots = StepShots()  # REQ-573 (amended 2026-11-07): the current step's pictures; replaced at each step start
    # REQ-420: track the live marker-visible screenshot from the most recent
    # REQ-052 confirmation loop. _record_step uses it as evidence so the
    # dashboard's "Marker" thumbnail shows where the AI was targeting on
    # every coord-action step, not just on confirmation_unverified failure.
    # Cleared at the start of each step so stale markers don't leak across.
    iteration = 0  # global iteration counter for CDP step numbers

    await ws_send({"type": "start_run", "run_id": run.run_id})

    try:
        # Single-step injection: feed agent ONE step at a time
        for step_idx, step_text in enumerate(step_texts):
            if run.abort_requested:
                _pad_remaining_steps(
                    run, StepStatus.FAILED, on_step_complete, None,
                    verification_method="aborted_by_user",
                )
                run.status = RunStatus.ABORTED
                run.status_message = "Stopped by user"
                break

            run.current_step = step_idx + 1
            run.status_message = f"Step {step_idx + 1}/{len(step_texts)}: {step_text[:50]}"
            logger.info("=== STEP %d/%d: %s ===", step_idx + 1, len(step_texts), step_text[:60])
            # REQ-576: stamp when this step BEGAN so the report shows a real duration
            # (previously _record_step set started_at and finished_at back-to-back -> 0ms).
            run._step_started_at = time.time()
            shots = StepShots()  # REQ-573: this step's Before, After, their times and its action count

            step_done = False

            # REQ-561: per-step accumulating tool-calling conversation. Context is
            # RESET here (criterion 7) so a prior step's/page's layout can't poison
            # this step. The conversation then GROWS: each tool call + the screenshot
            # it produced persist as turns, giving the model visual memory across
            # scrolls (the fix for the off-screen-header / step-9 failure).
            safe_step = step_text.replace("{", "{{").replace("}", "}}")
            history_text = ("\n".join(completed_history[-5:]) if completed_history
                            else "Nothing yet — this is the first step.")

            iteration += 1
            cap = await _capture_screenshot(ws_send, ws_receive_queue, run, iteration)
            if cap is None:
                logger.warning("Step %d: initial screenshot failed", step_idx + 1)
                shots.missing = "the browser returned no screenshot at the start of the step"
                _record_step(run, step_idx, "no_screenshot", {},
                             StepStatus.FAILED, on_step_complete, shots,
                             None, verification_method="screenshot_timeout")
                _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, None)
                run.status = RunStatus.ABORTED
                run.status_message = f"Step {step_idx + 1}: no screenshot from extension"
                break
            shots.before, shots.before_at = cap["b64"], cap.get("at") or time.time()
            cur = cap
            ss_id = 1

            system = AGENT_SYSTEM.format(step_text=safe_step, history=history_text)
            messages = [
                {"role": "system", "content": system},
                _image_user_msg(ss_id, cap, "initial view"),
            ]

            for attempt in range(MAX_STEP_ITERS):
                if run.abort_requested:
                    _pad_remaining_steps(
                        run, StepStatus.FAILED, on_step_complete, None,
                        verification_method="aborted_by_user",
                    )
                    run.status = RunStatus.ABORTED
                    run.status_message = "Stopped by user"
                    step_done = True
                    break

                # Call the model on the FULL accumulated conversation.
                def _call_ai():
                    r = _provider_call_chat(
                        "agent", messages, tools=TOOLS,
                        max_completion_tokens=500, timeout=60,
                    )
                    if r.status_code != 200:
                        # REQ-579: WARNING not ERROR — a non-200 here may be a TRANSIENT 5xx
                        # that the retry loop absorbs (REQ-579). Logging ERROR would spam alerts
                        # for calls that ultimately SUCCEED. The body is still captured; the
                        # call site logs ERROR only when the run actually aborts.
                        logger.warning("Platform API non-200 %d: %s", r.status_code, r.text[:500])
                    r.raise_for_status()
                    return r.json()

                # REQ-579: retry TRANSIENT upstream errors (5xx / 429 / timeout / connection
                # drop) with bounded exponential backoff instead of aborting the whole run on
                # the first blip. 4xx / parse errors still fail fast.
                data, ai_exc = await _call_ai_with_retries(_call_ai, run, step_idx)

                if data is None:
                    if run.abort_requested:
                        _pad_remaining_steps(
                            run, StepStatus.FAILED, on_step_complete, None,
                            verification_method="aborted_by_user")
                        run.status = RunStatus.ABORTED
                        run.status_message = "Stopped by user"
                        step_done = True
                        break
                    # Per-attempt retries are already logged (as warnings) inside the helper;
                    # don't assert a fixed attempt count here (a fail-fast 4xx makes only one).
                    logger.error("Step %d AI call failed: %s", step_idx + 1, ai_exc)
                    _record_step(run, step_idx, "ai_error", {"error": str(ai_exc)},
                                 StepStatus.FAILED, on_step_complete, shots,
                                 verification_method="ai_error")
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, None)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"AI call failed: {ai_exc}"
                    step_done = True
                    break

                usage = data.get("usage", {})
                from backend.audit import log_consumption
                log_consumption("agent_step", data.get("model", AGENT_MODEL),
                                usage.get("total_tokens", 0))

                choice = data.get("choices", [{}])[0].get("message", {}) or {}
                tool_calls = choice.get("tool_calls", []) or []
                reasoning = choice.get("content", "") or ""
                # REQ-561: append a NORMALIZED assistant turn (canonical
                # OpenAI-wire fields only). Appending the raw provider dict can carry
                # extraneous fields (refusal/stop_reason/etc.) that the Platform's
                # Anthropic shim rejects — breaking the multi-turn, model-agnostic path.
                assistant_msg = {"role": "assistant", "content": choice.get("content") or ""}
                if tool_calls:
                    # REQ-561: we honor only the FIRST tool call, so the
                    # appended assistant turn must carry ONLY that one — otherwise the extra
                    # tool_calls get no matching tool result and the NEXT request 400s
                    # (every tool_call requires a tool response). Slice to [0].
                    if len(tool_calls) > 1:
                        logger.info("Step %d iter %d: model emitted %d tool calls; honoring the first",
                                    step_idx + 1, attempt + 1, len(tool_calls))
                    assistant_msg["tool_calls"] = [tool_calls[0]]
                messages.append(assistant_msg)

                if not tool_calls:
                    logger.info("Step %d iter %d: no tool call — nudging (%s)",
                                step_idx + 1, attempt + 1, reasoning[:60])
                    messages.append({"role": "user", "content":
                        "You did not call a tool. Call exactly ONE tool now "
                        "(an action, or done/stuck)."})
                    continue

                tool = tool_calls[0]
                tcid = tool.get("id")
                func = tool.get("function", {})
                tool_name = func.get("name", "unknown")
                raw_args = func.get("arguments", "")
                try:
                    tool_args = json.loads(raw_args) if raw_args else {}
                except (json.JSONDecodeError, TypeError):
                    messages.append({"role": "tool", "tool_call_id": tcid or "unknown",
                                     "content": "error: could not parse arguments; retry"})
                    continue

                logger.info("Step %d iter %d: %s(%s)",
                            step_idx + 1, attempt + 1, tool_name, json.dumps(tool_args)[:80])

                if tool_name == "done":
                    result = tool_args.get("result", "pass")
                    summary = tool_args.get("summary", "")
                    if result == "pass":
                        _record_step(run, step_idx, step_text[:40], tool_args,
                                     StepStatus.PASSED, on_step_complete, shots, reasoning,
                                     extra={"step_summary": summary},  # REQ-582
                                     verification_method="agent_done_pass",
                                     marker_screenshot_b64=None)
                        completed_history.append(f"Step {step_idx + 1}: {step_text} -> PASS")
                        step_done = True
                        break
                    _record_step(run, step_idx, step_text[:40], tool_args,
                                 StepStatus.FAILED, on_step_complete, shots, reasoning,
                                 extra={"step_summary": summary},  # REQ-582
                                 verification_method="agent_done_fail",
                                 marker_screenshot_b64=None)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, None)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"Step {step_idx + 1} failed: {summary}"
                    step_done = True
                    break

                if tool_name == "stuck":
                    _record_step(run, step_idx, step_text[:40], tool_args,
                                 StepStatus.FAILED, on_step_complete, shots, reasoning,
                                 extra={"step_summary": tool_args.get("reason", "")},  # REQ-582
                                 verification_method="agent_stuck",
                                 marker_screenshot_b64=None)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, None)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"Stuck at step {step_idx + 1}: {tool_args.get('reason', '')}"
                    step_done = True
                    break

                # REQ-562: draw a NON-OBSCURING pointer at the target BEFORE the click so a
                # watching user sees where the agent is about to act (human-like). The pointer
                # is for the USER only; AI screenshots stay clean (the capture below drops
                # keep_marker). No extra AI call — the coords are already in the model response.
                if tool_name in ("click", "type_text") and isinstance(tool_args, dict):
                    mx, my = tool_args.get("x"), tool_args.get("y")
                    is_sentinel = (tool_name == "type_text"
                                   and (mx in (None, 0)) and (my in (None, 0)))
                    if mx is not None and my is not None and not is_sentinel:
                        # REQ-562: the pointer is cosmetic — a failure here must NOT
                        # break the run / orphan the tool call. Try/except, then click anyway.
                        try:
                            iteration += 1
                            css_x, css_y = _to_css(int(mx), int(my),
                                                   cur["image_width"], cur["image_height"],
                                                   cur["viewport_width"], cur["viewport_height"])
                            await ws_send({"type": "show_marker", "step": iteration,
                                           "x": css_x, "y": css_y})
                            await _wait_for_message("marker_result", iteration,
                                                    ws_receive_queue, timeout=3, run=run)
                            if POINTER_DWELL_S > 0:
                                await asyncio.sleep(POINTER_DWELL_S)  # user sees the pointer first
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.warning("REQ-562 pointer failed (%s); proceeding to click", exc)

                # REQ-559/048: execute the action; _execute_tool translates coords to CSS.
                # REQ-561 Option A: NO pre-click confirm/gating — the next (clean) screenshot
                # + REQ-044 state-change check verify.
                iteration += 1
                if (tool_name in ("click", "type_text") and isinstance(tool_args, dict)
                        and tool_args.get("x") is not None and tool_args.get("y") is not None):
                    # REQ-573: the marker's picture and coordinates belong to the same aimed action
                    shots.aim = {"b64": cur["b64"], "args": dict(tool_args)}
                try:
                    tool_result = await _execute_tool(
                        tool_name, tool_args, ws_send, ws_receive_queue, run, iteration,
                        image_width=cur["image_width"], image_height=cur["image_height"],
                        viewport_width=cur["viewport_width"], viewport_height=cur["viewport_height"],
                        viewport_dpr=cur.get("viewport_dpr"),
                        scroll_x=cur.get("scroll_x"), scroll_y=cur.get("scroll_y"))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("Step %d tool %s failed: %s", step_idx + 1, tool_name, exc)
                    tool_result = "failed"
                shots.did.append({"tool": tool_name, "args": _public_args(tool_name, tool_args), "result": tool_result,
                                  "at": time.time()})  # REQ-573: what the step did, for the record; typed text stays out

                # REQ-035: optimistic focus pass for non-mergeable click-on-input.
                if (attempt == 0 and tool_name == "click" and tool_result == "done"
                        and _is_click_on_input(step_text)):
                    # REQ-573: the click is a page action and its After is captured, or stated missing
                    iteration += 1
                    focus_cap = await _capture_screenshot(ws_send, ws_receive_queue, run, iteration)
                    shots.actions += 1
                    if focus_cap is None:
                        shots.after, shots.after_at = None, None
                        shots.missing = "the browser returned no screenshot after the focus click"
                    else:
                        shots.after, shots.after_at = focus_cap["b64"], focus_cap.get("at") or time.time()
                    _record_step(
                        run, step_idx, step_text[:40], tool_args,
                        StepStatus.PASSED, on_step_complete, shots,
                        reasoning="REQ-035: focus state not visually verifiable; passing after successful click",
                        extra={"click_x": tool_args.get("x"), "click_y": tool_args.get("y")},
                        verification_method="optimistic_focus",
                    )
                    completed_history.append(
                        f"Step {step_idx + 1}: {step_text} -> PASS (optimistic_focus)")
                    step_done = True
                    break

                # Append the tool result, then the resulting screenshot as a new image turn
                # (REQ-561 visual memory). REQ-562: capture WITHOUT keep_marker so the AI
                # frame is CLEAN — the pre-click pointer is cleared by this take_screenshot.
                messages.append({"role": "tool", "tool_call_id": tcid or "unknown",
                                 "content": f"{tool_name} -> {tool_result}"})

                # REQ-570: after a successful scroll, use the FRAME-STABILITY gate — capture
                # until two consecutive frames are pixel-identical (the page has stopped
                # moving) — instead of a time estimate (supersedes the REQ-566 flat sleep).
                # Other tools act on an already-static page, so a single capture is enough.
                iteration += 1
                if tool_name == "scroll" and tool_result == "scrolled":
                    cap = await _capture_stable_screenshot(ws_send, ws_receive_queue, run, iteration)
                else:
                    cap = await _capture_screenshot(ws_send, ws_receive_queue, run, iteration)
                if cap is None:
                    logger.warning("Step %d: post-action screenshot failed", step_idx + 1)
                    shots.actions += 1
                    shots.after, shots.after_at = None, None  # an earlier action's picture is not this After
                    shots.missing = f"the browser returned no screenshot after {tool_name}"
                    _record_step(run, step_idx, "no_screenshot", {},
                                 StepStatus.FAILED, on_step_complete, shots,
                                 None, verification_method="screenshot_timeout")
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, None)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"Step {step_idx + 1}: no screenshot after {tool_name}"
                    step_done = True
                    break
                shots.after, shots.after_at = cap["b64"], cap.get("at") or time.time()
                shots.actions += 1
                cur = cap
                ss_id += 1
                # REQ-561 #7: on a hard page navigation, RESET the visual
                # context — the prior page's screenshots/coordinates are stale and
                # must not poison grounding on the new page. Keep the system turn.
                if tool_name == "navigate" and tool_result not in ("timeout", "failed"):
                    ss_id = 1
                    messages = [messages[0], _image_user_msg(ss_id, cap, "after navigate (new page)")]
                    continue
                if tool_result in ("timeout", "failed"):
                    _what = f"after {tool_name} (transport {tool_result}; retry or adjust)"
                else:
                    _what = f"after {tool_name}"
                messages.append(_image_user_msg(ss_id, cap, _what))

            else:
                if not step_done:
                    _record_step(run, step_idx, step_text[:40], {},
                                 StepStatus.FAILED, on_step_complete, shots,
                                 verification_method="max_attempts",
                                 marker_screenshot_b64=None)
                    _pad_remaining_steps(run, StepStatus.FAILED, on_step_complete, None)
                    run.status = RunStatus.ABORTED
                    run.status_message = f"Step {step_idx + 1} exceeded max attempts"
                    break

            if run.status == RunStatus.ABORTED:
                break

        else:
            run.status = RunStatus.COMPLETED
            run.status_message = f"All {len(step_texts)} steps passed"

    finally:
        run.finished_at = time.time()
        await ws_send({"type": "finish_run",
                       "summary": run.status_message or run.status.value})
        logger.info("Agent run %s finished: %s (%d iterations)",
                     run.run_id, run.status.value, len(run.results))


def _public_args(tool_name, args):
    """REQ-573 (amended 2026-11-07) clause 7: what a type_text action typed never leaves the engine. Every
    record of the action (the run's results and their stream, the traces, the evidence record, the report)
    keeps the tool, the coordinates and the text's length only."""
    if not isinstance(args, dict):
        return args
    if tool_name == "type_text" and "text" in args:
        text = args.get("text")
        return {**{k: v for k, v in args.items() if k != "text"}, "text_chars": len(text) if isinstance(text, str) else 0}
    return dict(args)


class StepShots:
    """REQ-573 (amended 2026-11-07): one step's pictures, as the engine saw them.

    before:   the page captured when the step started, before any action (what the AI read first).
    after:    the page captured after the step's last action, on which the result was assessed.
    aim:      {"b64", "args"}: the capture the AI chose its last click or typing on, with those
              coordinates, so the marker overlay is drawn on the page the coordinates belong to.
    actions:  how many page actions the step made; 0 is a checking step (one picture, "Checked").
    missing:  why a picture is missing, when the browser returned none.
    Each goes into the evidence under its own label with its capture time, never under another's."""

    __slots__ = ("before", "before_at", "after", "after_at", "aim", "actions", "missing", "did")

    def __init__(self):
        self.before = self.before_at = self.after = self.after_at = self.aim = self.missing = None
        self.actions = 0
        self.did = []  # each page action: {"tool", "args", "result", "at"}, in order, for the record

    def evidence(self):
        """What evidence.py reads: capture_semantics 2 means the pictures carry their true labels."""
        ev = {"capture_semantics": 2, "actions": self.actions}
        if self.before:
            ev["before_screenshot"] = f"data:image/png;base64,{self.before}"
            ev["before_at"] = self.before_at
        if self.after:
            ev["after_screenshot"] = f"data:image/png;base64,{self.after}"
            ev["after_at"] = self.after_at
        if self.missing:
            ev["missing"] = self.missing
        if self.did:
            ev["actions_done"] = list(self.did)
        return ev


def _pad_remaining_steps(run, terminal_status, on_step_complete=None,
                         last_screenshot_b64=None, verification_method=None):
    """Pad run.results so every compiled step has a result for the dashboard.

    REQ-573 (amended 2026-11-07): a padded step was not run, so it carries no picture; the
    `last_screenshot_b64` parameter is kept for older callers and ignored.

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
        pad.result_data = {"status": pad_data_status, "verification_method": verification_method,
                           "evidence": {"capture_semantics": 2, "actions": 0, "not_run": True}}
        run.results.append(pad)
        if on_step_complete:
            on_step_complete(step_dict, pad)


def _record_step(run, iteration, tool_name, tool_args, status,
                 on_step_complete, shots=None, reasoning=None,
                 extra=None, verification_method=None,
                 marker_screenshot_b64=None, screenshot_b64=None):
    """Record a step result with full evidence.

    shots: the step's StepShots (REQ-573, amended 2026-11-07): Before, After, their capture times,
    the action count and a missing-picture reason go into the evidence under their own labels. An
    older caller may still pass one base64 picture; it is recorded as the state after the step.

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
    # REQ-573: carry the user's original step text (from the compiled step's user_text /
    # description) into the evidence so the PDF report labels the step with the user's
    # wording, not this synthesized tool-call intent. Guarded — runs from raw script_text
    # may have no run.steps entry.
    _orig = run.steps[iteration] if (run.steps and iteration < len(run.steps)) else {}
    public_args = _public_args(tool_name, tool_args)  # REQ-573 clause 7: no typed text in any record of the step
    step_dict = {
        "step_number": iteration + 1,
        "intent": f"{tool_name}({json.dumps(public_args)[:60]})",
        "action_type": tool_name,
        "user_text": _orig.get("user_text") or _orig.get("description") or "",
        # REQ-573 clause 2: the compiled step's expected result is the compiler's reading, so the record
        # marks it inferred; the report never shows it as an approved criterion.
        "expected_result": _orig.get("expected_result") or "",
        "criterion_source": "inferred" if _orig.get("expected_result") else "",
    }
    step_result = StepResult(step_number=iteration + 1)
    # REQ-576: real per-step duration — started_at is when the step BEGAN (stamped on `run`
    # at the loop top), not "now"; finished_at is now. Falls back to now if unset.
    step_result.started_at = getattr(run, "_step_started_at", None) or time.time()
    step_result.finished_at = time.time()
    step_result.status = status
    step_result.action_sent = step_dict
    step_result.result_data = {
        "tool": tool_name,
        "args": public_args,
        "status": "done" if status == StepStatus.PASSED else "failed",
    }
    if shots is None and screenshot_b64:  # an older caller's keyword for the one picture
        shots = screenshot_b64
    if isinstance(shots, str):  # an older caller with one picture: the state after the step
        legacy, shots = shots, StepShots()
        shots.after, shots.after_at, shots.actions = legacy, time.time(), 1
    if shots is not None:
        step_result.result_data["evidence"] = shots.evidence()
        aim_rec = shots.aim if isinstance(shots.aim, dict) and shots.aim.get("b64") else None
        base = (aim_rec or {}).get("b64") or shots.before or shots.after  # the page the AI aimed on
        # REQ-420: prefer the LIVE marker-visible screenshot (from REQ-052
        # confirmation loop) over the synthetic red-dot overlay. The live
        # marker shows the actual rendered position on the actual page,
        # capturing any layout shifts that happened between the AI's
        # screenshot and the click. Fall back to REQ-049 synthetic overlay
        # when no live marker is available.
        # REQ-573 (amended 2026-11-07): the step's last click or typing, with its coordinates, is
        # where the AI aimed; the agent loop records a step under its instruction, not its tool.
        if aim_rec is not None and not marker_screenshot_b64 and tool_name not in ("click", "type_text"):
            tool_name_for_marker, tool_args = "click", aim_rec["args"]  # the coordinates of the picture in `base`
        else:
            tool_name_for_marker = tool_name
        if marker_screenshot_b64:
            step_result.result_data["evidence"]["marker_screenshot"] = (
                f"data:image/png;base64,{marker_screenshot_b64}"
            )
        elif tool_name_for_marker in ("click", "type_text") and base and isinstance(tool_args, dict):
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
                        base64.b64decode(base), ax, ay)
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


def _coord_trace(tool, step, *, ai, css, img, vp, dpr, scroll, translated):
    """REQ-567 COORD_TRACE: one always-on line per click/type at the canonical transform
    point — what the model emitted (ai, in downscaled-image space), what was dispatched to
    CDP (css), and every dimension that drives the map (img, vp, dpr, scroll). This is the
    instrument for diagnosing per-machine coord drift (the Y-too-low report 2026-06-07):
    if ai==css the transform is identity (img dims == vp dims); if css_y is amplified vs ai_y
    the Y aspect is skewed. Survives evidence eviction (lands in Cloud Logging). Re-adds the
    REQ-538 #3 telemetry dropped in the REQ-559 rewrite. Keyword-only tuple args (ai/css/img/
    vp/scroll are 2-tuples) so the 12 values can't be transposed by a future edit. `translated`
    MUST reflect whether _to_css ACTUALLY ran for this call (not just the global flag)."""
    logger.info(
        "REQ-567 COORD_TRACE step=%s tool=%s ai=(%s,%s) css=(%s,%s) img=%sx%s vp=%sx%s "
        "dpr=%s scroll=(%s,%s) translated=%s",
        step, tool, ai[0], ai[1], css[0], css[1], img[0], img[1], vp[0], vp[1],
        dpr, scroll[0], scroll[1], translated)


# REQ-561: _ADJUST_RE / _extract_label / _extract_verdict / _confirm_click_position
# (the REQ-052/REQ-421 pre-click confirm loop) REMOVED — superseded by the accumulating
# tool-calling loop + post-click REQ-044 check (Option A, 2026-06-07).
async def _execute_tool(name, args, ws_send, ws_receive_queue, run, iteration,
                        image_width=None, image_height=None,
                        viewport_width=None, viewport_height=None,
                        viewport_dpr=None, scroll_x=None, scroll_y=None):
    """Execute a tool via the extension's CDP layer.

    REQ-048: when image_width/height differ from viewport_width/height (e.g.
    Retina capture vs CSS viewport), click and type_text coordinates emitted
    by the agent (image-pixel space) are translated to CSS-pixel space before
    WebSocket dispatch. When dimension args are omitted (legacy callers,
    tests), coords pass through unchanged for backwards-compat.
    """
    # Backwards-compat: if any dim is missing, skip translation.
    _translate = all(d and d > 0 for d in
                     (image_width, image_height, viewport_width, viewport_height))

    if name == "click":
        # NOTE: click ALWAYS has x,y in the schema (both required), so
        # we don't need `is not None` here — JSON-schema validation
        # guarantees they're present. We use `args.get(..., 0)` only
        # as a defensive default if the model returns a malformed call.
        ai_x, ai_y = args.get("x", 0), args.get("y", 0)
        if _translate:
            x, y = _to_css(ai_x, ai_y, image_width, image_height,
                           viewport_width, viewport_height)
        else:
            x, y = ai_x, ai_y
        _coord_trace("click", iteration, ai=(ai_x, ai_y), css=(x, y),
                     img=(image_width, image_height), vp=(viewport_width, viewport_height),
                     dpr=viewport_dpr, scroll=(scroll_x, scroll_y), translated=_translate)
        await ws_send({"type": "click_at", "step": iteration, "x": x, "y": y})
        result = await _wait_for_message(
            "action_result", iteration, ws_receive_queue, timeout=10, run=run)
        await asyncio.sleep(0.5)
        status = result.get("status", "unknown") if result else "timeout"
        return status

    if name == "type_text":
        text = args.get("text", "")
        # REQ-033: x,y are optional — when provided, extension clicks then types
        # in one atomic action; when omitted (or 0), types at current focus.
        # Per the REQ-033 contract, 0 is the sentinel for "no coord, focus only"
        # — so a `0` value here is NOT a literal coordinate. We intentionally
        # use truthiness (not `is not None`) to preserve that contract; the
        # the `is not None` concern does NOT apply here.
        ai_x = args.get("x", 0) or 0
        ai_y = args.get("y", 0) or 0
        did_translate = bool(_translate and ai_x and ai_y)
        if did_translate:
            x, y = _to_css(ai_x, ai_y, image_width, image_height,
                           viewport_width, viewport_height)
        else:
            x, y = ai_x, ai_y
        # translated reflects whether _to_css ACTUALLY ran — focus-only typing (x=y=0
        # sentinel) logs translated=False even though the global dims are present.
        _coord_trace("type_text", iteration, ai=(ai_x, ai_y), css=(x, y),
                     img=(image_width, image_height), vp=(viewport_width, viewport_height),
                     dpr=viewport_dpr, scroll=(scroll_x, scroll_y), translated=did_translate)
        await ws_send({"type": "type_at", "step": iteration,
                       "x": x, "y": y, "value": text})
        result = await _wait_for_message(
            "action_result", iteration, ws_receive_queue, timeout=10, run=run)
        return result.get("status", "unknown") if result else "timeout"

    if name == "navigate":
        url = args.get("url", "")
        await ws_send({"type": "execute_action", "step": iteration,
                       "action": {"action_type": "navigate", "target": url}})
        result = await _wait_for_message(
            "action_result", iteration, ws_receive_queue, timeout=30, run=run)
        await asyncio.sleep(2)
        return result.get("status", "unknown") if result else "timeout"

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

    # REQ-559: get_focused_element handler removed (vision-only, REQ-528). The
    # extension no longer answers query_focused_element, so this would only hang.

    if name in ("done", "stuck"):
        return name

    return f"unknown tool: {name}"
