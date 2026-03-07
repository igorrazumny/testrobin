"""TestRobin Agent — WebSocket client connecting to backend orchestrator.

The agent registers with the backend, receives action commands,
executes them via pyautogui on the local screen, and sends back results
including before/after screenshots for evidence.
"""

import json
import logging
import time

from agent.capture import capture_before_after, capture_screen_b64, get_screen_size
from agent.config import (
    AGENT_ID,
    BACKEND_URL,
)
from agent.executor import execute_action

logger = logging.getLogger("testrobin.agent")


def run_agent(backend_url: str = BACKEND_URL, agent_id: str = AGENT_ID):
    """Connect to backend and process commands in a loop.

    Uses synchronous websocket-client (not asyncio) per project rules.
    Reconnects on disconnect with exponential backoff.
    """
    import websocket

    backoff = 1
    max_backoff = 60
    screen_size = get_screen_size()
    logger.info("Agent %s starting, screen %dx%d", agent_id, *screen_size)

    while True:
        try:
            logger.info("Connecting to %s", backend_url)
            ws = websocket.create_connection(backend_url, timeout=30)

            # Register with backend
            ws.send(json.dumps({
                "type": "register",
                "session_id": agent_id,
                "agent_type": "local",
                "screen_size": {"width": screen_size[0], "height": screen_size[1]},
            }))

            reg_resp = json.loads(ws.recv())
            if reg_resp.get("type") != "registered":
                logger.error("Registration failed: %s", reg_resp)
                ws.close()
                time.sleep(backoff)
                continue

            logger.info("Registered as %s", agent_id)
            backoff = 1  # reset on successful connect

            # Command loop
            while True:
                raw = ws.recv()
                msg = json.loads(raw)
                msg_type = msg.get("type", "")

                if msg_type == "execute_action":
                    _handle_execute(ws, msg, screen_size)

                elif msg_type == "ping":
                    ws.send(json.dumps({"type": "pong"}))

                elif msg_type == "read_dom":
                    # Local agent has no DOM — send screen info instead
                    ws.send(json.dumps({
                        "type": "dom_state",
                        "data": {
                            "agent_type": "local",
                            "screen_size": {"width": screen_size[0],
                                            "height": screen_size[1]},
                            "screenshot": capture_screen_b64(),
                        },
                    }))

                else:
                    logger.debug("Ignoring message type: %s", msg_type)

        except KeyboardInterrupt:
            logger.info("Agent shutting down")
            break
        except Exception as e:
            logger.warning("Connection lost: %s. Reconnecting in %ds", e, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)


def _handle_execute(ws, msg: dict, screen_size: tuple[int, int]):
    """Handle an execute_action command from the orchestrator."""
    step = msg.get("step", 0)
    action = msg.get("action", {})
    logger.info("Step %d: executing %s", step, action.get("action_type", "?"))

    # Capture before/after screenshots around action execution
    result = {"status": "error", "error": "not executed"}

    def do_action():
        nonlocal result
        result = execute_action(action, screen_size=screen_size)

    evidence = capture_before_after(do_action)

    # Send result back
    ws.send(json.dumps({
        "type": "action_result",
        "step": step,
        "data": {
            **result,
            "evidence": {
                "before_screenshot": evidence["before"],
                "after_screenshot": evidence["after"],
                "timestamp": evidence["captured_at_after"],
            },
        },
    }))
    logger.info("Step %d: %s", step, result.get("status", "?"))
