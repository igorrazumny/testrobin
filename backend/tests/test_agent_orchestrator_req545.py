"""REQ-545 + REQ-547 tests for the agent_orchestrator routing predicate, flag
safety, and the generic-grounder live-capture CONTRACT.

REQ-547 mandates a harnessed async test for the WebSocket capture contract — the
gap that let the 'screenshot' vs 'screenshot_result' typo ship and crash every
matrix step live. _generic_capture is extracted to module level for exactly this.
"""
from __future__ import annotations

import asyncio
import base64

import pytest

from backend import agent_orchestrator as ao


def test_generic_flag_defaults_off():
    # Default OFF -> prod/REQ-542 path unchanged until explicitly enabled.
    assert ao.GENERIC_GROUNDING_ENABLED is False


def test_use_generic_grounding_routing(monkeypatch):
    # Flag OFF: never routes to generic, regardless of step text.
    monkeypatch.setattr(ao, "GENERIC_GROUNDING_ENABLED", False)
    assert ao._use_generic_grounding("type_text", "Your answer") is False
    assert ao._use_generic_grounding("click", "the Rarely checkbox in the DCA row of the matrix") is False

    # Flag ON.
    monkeypatch.setattr(ao, "GENERIC_GROUNDING_ENABLED", True)
    # type_text always routes to generic (step-11 was the legacy-loop failure).
    assert ao._use_generic_grounding("type_text", "type your answer") is True
    assert ao._use_generic_grounding("type_text", "") is True
    # click routes to generic ONLY for genuine matrix-CELL semantics.
    assert ao._use_generic_grounding(
        "click", 'the "Rarely" checkbox in the "BCSQLS" row of the familiarity matrix') is True
    assert ao._use_generic_grounding("click", "select the option in column 4") is True
    # layout "row" prose (step 3) must NOT route to generic.
    assert ao._use_generic_grounding(
        "click", "Click the Clear form link, located in a navigation row that also contains Next") is False
    assert ao._use_generic_grounding("click", "Click Next in the bottom row") is False
    # simple CTA clicks stay on the proven REQ-542 path.
    assert ao._use_generic_grounding("click", "Click the Submit button") is False
    assert ao._use_generic_grounding("click", "Clear form") is False
    assert ao._use_generic_grounding("click", "") is False
    # other tools never use generic.
    assert ao._use_generic_grounding("scroll", "in the grid") is False


def test_generic_and_grid_predicates_are_independent(monkeypatch):
    # With BOTH flags on, a matrix click is generic-eligible; the loop must
    # check generic FIRST (wired in the async branch) so it doesn't also take
    # the grid path. Here we just assert both predicates report as designed.
    monkeypatch.setattr(ao, "GENERIC_GROUNDING_ENABLED", True)
    monkeypatch.setattr(ao, "GRID_GROUNDING_ENABLED", True)
    assert ao._use_generic_grounding("click", "Rarely in the grid") is True
    assert ao._use_grid_grounding("click") is True  # generic must win at the call site


# ── REQ-547: generic-grounder live-capture contract (harnessed async) ─────────

_GOOD_PNG = base64.b64encode(b"PNGDATA").decode()


def _counter():
    n = {"i": 0}
    def nxt():
        n["i"] += 1
        return 70000 + n["i"]
    return nxt


def test_generic_capture_matches_screenshot_result():
    # CONTRACT: the extension replies with type 'screenshot_result' echoing our
    # step; _generic_capture must match it and return the decoded bytes.
    q = asyncio.Queue()

    async def ws_send(msg):
        if msg["type"] == "take_screenshot":
            await q.put({"type": "screenshot_result", "step": msg["step"],
                         "data": {"screenshot": _GOOD_PNG}})

    out = asyncio.run(ao._generic_capture(ws_send, q, _counter(), None,
                                          attempts=1, timeout=2))
    assert out == b"PNGDATA"


def test_generic_capture_wrong_type_fails_loud():
    # REGRESSION GUARD for the shipped bug: a reply typed 'screenshot' (the wrong
    # type) must NOT match -> capture fails loud, never silently succeeds.
    q = asyncio.Queue()

    async def ws_send(msg):
        if msg["type"] == "take_screenshot":
            await q.put({"type": "screenshot", "step": msg["step"],   # WRONG type
                         "data": {"screenshot": _GOOD_PNG}})

    with pytest.raises(RuntimeError, match="no screenshot"):
        asyncio.run(ao._generic_capture(ws_send, q, _counter(), None,
                                        attempts=1, timeout=1))


def test_generic_capture_strips_data_prefix():
    q = asyncio.Queue()

    async def ws_send(msg):
        if msg["type"] == "take_screenshot":
            await q.put({"type": "screenshot_result", "step": msg["step"],
                         "data": {"screenshot": "data:image/png;base64," + _GOOD_PNG}})

    out = asyncio.run(ao._generic_capture(ws_send, q, _counter(), None,
                                          attempts=1, timeout=2))
    assert out == b"PNGDATA"


def test_generic_capture_retries_empty_then_succeeds():
    # Empty frame (no_test_tab / CDP null) on the 1st reply, good on the 2nd.
    q = asyncio.Queue()
    calls = {"n": 0}

    async def ws_send(msg):
        if msg["type"] == "take_screenshot":
            calls["n"] += 1
            sc = None if calls["n"] == 1 else _GOOD_PNG
            await q.put({"type": "screenshot_result", "step": msg["step"],
                         "data": {"screenshot": sc}})

    out = asyncio.run(ao._generic_capture(ws_send, q, _counter(), None,
                                          attempts=3, timeout=2))
    assert out == b"PNGDATA" and calls["n"] == 2


def test_generic_capture_all_empty_fails_loud():
    q = asyncio.Queue()

    async def ws_send(msg):
        if msg["type"] == "take_screenshot":
            await q.put({"type": "screenshot_result", "step": msg["step"],
                         "data": {"screenshot": None}})

    with pytest.raises(RuntimeError, match="no screenshot after 2 attempts"):
        asyncio.run(ao._generic_capture(ws_send, q, _counter(), None,
                                        attempts=2, timeout=2))


def test_generic_capture_wrong_step_id_does_not_match():
    # REQ-547: a screenshot_result with a MISMATCHED step id must NOT be matched
    # (else replies could cross between in-flight requests / the main loop).
    q = asyncio.Queue()

    async def ws_send(msg):
        if msg["type"] == "take_screenshot":
            await q.put({"type": "screenshot_result", "step": msg["step"] + 999,  # WRONG step
                         "data": {"screenshot": _GOOD_PNG}})

    with pytest.raises(RuntimeError, match="no screenshot"):
        asyncio.run(ao._generic_capture(ws_send, q, _counter(), None,
                                        attempts=1, timeout=1))


def test_generic_scroll_maps_scroll_result():
    # REQ-547: _generic_scroll awaits 'scroll_result' (+ sub-step id) and maps it.
    q = asyncio.Queue()

    async def ws_send(msg):
        if msg["type"] == "scroll_viewport":
            await q.put({"type": "scroll_result", "step": msg["step"],
                         "data": {"method": "wheel", "deltaY": 600, "scrollY": 600}})

    out = asyncio.run(ao._generic_scroll(ws_send, q, _counter(), "down", None, timeout=2))
    assert out.method == "wheel" and out.dy == 600 and out.window_moved


def test_generic_scroll_wrong_type_yields_none_method():
    # A reply typed 'scroll' (wrong) / a timeout -> method 'none' (window static)
    # so the capture loop's AI edge-check decides — never a false window-moved.
    q = asyncio.Queue()

    async def ws_send(msg):
        if msg["type"] == "scroll_viewport":
            await q.put({"type": "scroll", "step": msg["step"],   # WRONG type
                         "data": {"method": "wheel", "deltaY": 600}})

    out = asyncio.run(ao._generic_scroll(ws_send, q, _counter(), "down", None, timeout=1))
    assert out.method == "none" and not out.window_moved
