"""REQ-567: coordinate telemetry (COORD_TRACE per click/type, CAPTURE_TRACE per capture).

Split into its own module — the main test_agent_orchestrator.py is at the 1500-line cap.
These assert the instrument that diagnoses per-machine coord drift (the Y-too-low report)
from Cloud Logging, which survives the in-memory evidence eviction.
"""

import asyncio
import base64
import logging
from io import BytesIO

import pytest

import backend.agent_orchestrator as ao


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    """No real sleeps; _wait_for_message returns a generic 'done' (capture test overrides)."""
    async def _instant(_s):
        return None
    monkeypatch.setattr(ao.asyncio, "sleep", _instant)

    async def _wait(_t, _s, _q, timeout=10, run=None):  # noqa: ARG001
        return {"status": "done"}
    monkeypatch.setattr(ao, "_wait_for_message", _wait)


class _Send:
    def __init__(self):
        self.messages = []

    async def __call__(self, m):
        self.messages.append(m)


def _blob(caplog):
    return "\n".join(r.getMessage() for r in caplog.records)


def test_click_emits_coord_trace(caplog):
    """TC-REQ-567-01: a click logs COORD_TRACE with the ai->css transform + img/vp/dpr/scroll."""
    with caplog.at_level(logging.INFO):
        asyncio.run(ao._execute_tool(
            "click", {"x": 100, "y": 200}, _Send(), asyncio.Queue(), None, 7,
            image_width=640, image_height=480, viewport_width=1280, viewport_height=960,
            viewport_dpr=2, scroll_x=0, scroll_y=300))
    b = _blob(caplog)
    assert "COORD_TRACE" in b and "tool=click" in b
    assert "ai=(100,200)" in b and "css=(200,400)" in b  # _to_css 2x upscale
    assert "dpr=2" in b and "scroll=(0,300)" in b and "translated=True" in b


def test_type_text_with_coords_translates_true(caplog):
    """TC-REQ-567-02: type_text with real coords logs tool=type_text + translated=True."""
    with caplog.at_level(logging.INFO):
        asyncio.run(ao._execute_tool(
            "type_text", {"x": 100, "y": 200, "text": "hi"}, _Send(), asyncio.Queue(), None, 3,
            image_width=640, image_height=480, viewport_width=1280, viewport_height=960,
            viewport_dpr=2, scroll_x=0, scroll_y=0))
    b = _blob(caplog)
    assert "tool=type_text" in b and "css=(200,400)" in b and "translated=True" in b


def test_type_text_focus_only_translates_false(caplog):
    """REQ-567: focus-only type (x=y=0 sentinel) must log translated=False —
    the transform did NOT run even though the global dims are present."""
    with caplog.at_level(logging.INFO):
        asyncio.run(ao._execute_tool(
            "type_text", {"x": 0, "y": 0, "text": "hi"}, _Send(), asyncio.Queue(), None, 4,
            image_width=640, image_height=480, viewport_width=1280, viewport_height=960,
            viewport_dpr=2, scroll_x=0, scroll_y=0))
    b = _blob(caplog)
    assert "tool=type_text" in b and "translated=False" in b


def test_capture_emits_capture_trace(monkeypatch, caplog):
    """TC-REQ-567-03: each capture logs CAPTURE_TRACE with raw/downscaled/vp dims + dpr,
    and the capture dict carries viewport_dpr through to _execute_tool."""
    from PIL import Image
    buf = BytesIO()
    Image.new("RGB", (300, 200), (255, 255, 255)).save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    async def _wait(_t, _s, _q, timeout=15, run=None):  # noqa: ARG001
        return {"screenshot": "data:image/png;base64," + b64,
                "viewport": {"width": 150, "height": 100, "scrollX": 0, "scrollY": 50,
                             "devicePixelRatio": 2}}
    monkeypatch.setattr(ao, "_wait_for_message", _wait)

    with caplog.at_level(logging.INFO):
        cap = asyncio.run(ao._capture_screenshot(_Send(), asyncio.Queue(), None, 6))
    b = _blob(caplog)
    assert "CAPTURE_TRACE" in b and "raw=300x200" in b and "vp(css)=150x100" in b
    assert "dpr=2" in b and "scroll=(0,50)" in b
    assert cap["viewport_dpr"] == 2


def test_capture_empty_logs_reason(monkeypatch, caplog):
    """REQ-567: an empty/failed capture logs CAPTURE_EMPTY with a reason instead of
    silent None — so the investigator can tell 'no capture' from 'capture returned empty'."""
    async def _wait_empty(_t, _s, _q, timeout=15, run=None):  # noqa: ARG001
        return {"screenshot": ""}
    monkeypatch.setattr(ao, "_wait_for_message", _wait_empty)
    with caplog.at_level(logging.WARNING):
        cap = asyncio.run(ao._capture_screenshot(_Send(), asyncio.Queue(), None, 9))
    assert cap is None
    assert "CAPTURE_EMPTY" in _blob(caplog) and "empty_b64" in _blob(caplog)
