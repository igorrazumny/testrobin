"""TestRobin Agent — action executor via pyautogui (TR-504).

Translates orchestrator action commands into pyautogui calls.
Coordinates come from vision-based element grounding (TR-503).
"""

import logging
import time

from agent.config import ACTION_DELAY_MS

logger = logging.getLogger("testrobin.agent")

# Valid action types matching Phase 1 vocabulary
VALID_ACTIONS = {"click", "type", "clear", "select", "scroll", "navigate", "wait", "verify"}


def execute_action(action: dict, screen_size: tuple[int, int] | None = None) -> dict:
    """Execute a single action via pyautogui.

    Args:
        action: Dict with 'action_type' and relevant fields:
            - click: requires 'x', 'y'. Optional: 'button' (left/right/middle)
            - type: requires 'text'. Optional: 'x', 'y' to click first
            - clear: requires 'x', 'y' — triple-click + delete
            - select: requires 'x', 'y', 'value' — click dropdown + type value
            - scroll: requires 'direction' (up/down), 'amount' (int)
            - navigate: not applicable for thick clients (no-op)
            - wait: requires 'duration_ms'
            - verify: screenshot-only, no action needed
        screen_size: (width, height) for bounds checking. None = no checking.

    Returns:
        Dict with 'status' ('done' or 'error') and details.
    """
    import pyautogui

    action_type = action.get("action_type", "")
    if action_type not in VALID_ACTIONS:
        return {"status": "error", "error": f"Unknown action_type: {action_type}"}

    try:
        if action_type == "click":
            return _do_click(pyautogui, action, screen_size)
        elif action_type == "type":
            return _do_type(pyautogui, action, screen_size)
        elif action_type == "clear":
            return _do_clear(pyautogui, action, screen_size)
        elif action_type == "select":
            return _do_select(pyautogui, action, screen_size)
        elif action_type == "scroll":
            return _do_scroll(pyautogui, action)
        elif action_type == "navigate":
            return {"status": "done", "detail": "navigate is no-op for thick client agent"}
        elif action_type == "wait":
            return _do_wait(action)
        elif action_type == "verify":
            return {"status": "done", "detail": "verify: screenshot captured separately"}
        else:
            return {"status": "error", "error": f"Unhandled action: {action_type}"}
    except Exception as e:
        logger.error("Action %s failed: %s", action_type, e)
        return {"status": "error", "error": str(e)}
    finally:
        # Safety delay between actions
        time.sleep(ACTION_DELAY_MS / 1000.0)


def _validate_coords(x: int, y: int, screen_size: tuple[int, int] | None) -> str | None:
    """Validate coordinates are within screen bounds. Returns error message or None."""
    if x < 0 or y < 0:
        return f"Negative coordinates: ({x}, {y})"
    if screen_size:
        sw, sh = screen_size
        if x >= sw or y >= sh:
            return f"Coordinates ({x}, {y}) outside screen ({sw}x{sh})"
    return None


def _do_click(pyautogui, action: dict, screen_size) -> dict:
    x = int(action.get("x", 0))
    y = int(action.get("y", 0))
    button = action.get("button", "left")

    err = _validate_coords(x, y, screen_size)
    if err:
        return {"status": "error", "error": err}

    clicks = int(action.get("clicks", 1))
    pyautogui.click(x=x, y=y, button=button, clicks=clicks)
    logger.info("Click %s at (%d, %d) x%d", button, x, y, clicks)
    return {"status": "done", "action": "click", "x": x, "y": y}


def _do_type(pyautogui, action: dict, screen_size) -> dict:
    text = action.get("text", "")
    if not text:
        return {"status": "error", "error": "type action requires 'text'"}

    # Optional: click target first
    x = action.get("x")
    y = action.get("y")
    if x is not None and y is not None:
        x, y = int(x), int(y)
        err = _validate_coords(x, y, screen_size)
        if err:
            return {"status": "error", "error": err}
        pyautogui.click(x=x, y=y)
        time.sleep(0.1)

    pyautogui.typewrite(text, interval=0.02) if text.isascii() else pyautogui.write(text)
    logger.info("Typed %d chars", len(text))
    return {"status": "done", "action": "type", "chars": len(text)}


def _do_clear(pyautogui, action: dict, screen_size) -> dict:
    x = int(action.get("x", 0))
    y = int(action.get("y", 0))

    err = _validate_coords(x, y, screen_size)
    if err:
        return {"status": "error", "error": err}

    # Triple-click to select all, then delete
    pyautogui.click(x=x, y=y, clicks=3)
    time.sleep(0.05)
    pyautogui.press("delete")
    logger.info("Cleared field at (%d, %d)", x, y)
    return {"status": "done", "action": "clear", "x": x, "y": y}


def _do_select(pyautogui, action: dict, screen_size) -> dict:
    x = int(action.get("x", 0))
    y = int(action.get("y", 0))
    value = action.get("value", "")

    err = _validate_coords(x, y, screen_size)
    if err:
        return {"status": "error", "error": err}

    if not value:
        return {"status": "error", "error": "select action requires 'value'"}

    # Click dropdown, wait for it to open, then type value
    pyautogui.click(x=x, y=y)
    time.sleep(0.3)
    pyautogui.typewrite(value, interval=0.02) if value.isascii() else pyautogui.write(value)
    time.sleep(0.1)
    pyautogui.press("enter")
    logger.info("Selected '%s' at (%d, %d)", value[:30], x, y)
    return {"status": "done", "action": "select", "x": x, "y": y, "value": value}


def _do_scroll(pyautogui, action: dict) -> dict:
    direction = action.get("direction", "down")
    amount = int(action.get("amount", 3))

    clicks = amount if direction == "up" else -amount
    pyautogui.scroll(clicks)
    logger.info("Scroll %s by %d", direction, amount)
    return {"status": "done", "action": "scroll", "direction": direction, "amount": amount}


def _do_wait(action: dict) -> dict:
    duration_ms = int(action.get("duration_ms", 1000))
    # Cap at 30 seconds
    duration_ms = min(duration_ms, 30_000)
    time.sleep(duration_ms / 1000.0)
    logger.info("Waited %d ms", duration_ms)
    return {"status": "done", "action": "wait", "duration_ms": duration_ms}
