"""TestRobin Agent — screen capture module (TR-502).

Captures screenshots for vision-based element grounding and evidence recording.
Platform-aware: uses pyautogui with Pillow for cross-platform support.
"""

import base64
import io
import logging
import time

logger = logging.getLogger("testrobin.agent")


def capture_screen(region: tuple[int, int, int, int] | None = None) -> bytes:
    """Capture screenshot as PNG bytes.

    Args:
        region: Optional (x, y, width, height) to capture a specific area.
                None captures the full primary screen.

    Returns:
        PNG image bytes.
    """
    import pyautogui

    img = pyautogui.screenshot(region=region)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def capture_screen_b64(region: tuple[int, int, int, int] | None = None) -> str:
    """Capture screenshot as base64-encoded PNG string."""
    png_bytes = capture_screen(region=region)
    return base64.b64encode(png_bytes).decode("ascii")


def capture_before_after(action_fn, delay_ms: int | None = None) -> dict:
    """Capture before/after screenshots around an action.

    Args:
        action_fn: Callable that performs the action (called between captures).
        delay_ms: Milliseconds to wait after action before capturing 'after'.

    Returns:
        Dict with 'before' and 'after' base64 PNG screenshots and timing info.
    """
    if delay_ms is None:
        from agent.config import SCREENSHOT_DELAY_MS
        delay_ms = SCREENSHOT_DELAY_MS

    before = capture_screen_b64()
    t_before = time.time()

    action_fn()

    time.sleep(delay_ms / 1000.0)
    after = capture_screen_b64()
    t_after = time.time()

    return {
        "before": before,
        "after": after,
        "captured_at_before": t_before,
        "captured_at_after": t_after,
    }


def get_screen_size() -> tuple[int, int]:
    """Get primary screen dimensions."""
    import pyautogui
    size = pyautogui.size()
    return (size.width, size.height)
