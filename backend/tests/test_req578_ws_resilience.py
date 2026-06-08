"""REQ-578: survive a transient WebSocket drop mid-run. The extension buffers+resends on
reconnect (JS — verified manually + node --check, per the requirement); these tests cover the
BACKEND backstop: _capture_screenshot re-requests a timed-out frame instead of aborting on the
first miss, and stops early on user abort."""

import asyncio
import base64
from io import BytesIO

import pytest

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

import backend.agent_orchestrator as ao  # noqa: E402


def _png_b64():
    buf = BytesIO()
    Image.new("RGB", (20, 10), (255, 255, 255)).save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_req578_capture_re_requests_on_timeout(monkeypatch):
    """A timed-out screenshot is RE-REQUESTED (the extension reconnects+resends in ~3s)
    instead of returning None and aborting the run on one lost frame."""
    sends = []

    async def ws_send(m):
        sends.append(m)

    seq = iter([None, None,  # two transient timeouts (WS blip)
                {"screenshot": "data:image/png;base64," + _png_b64(),
                 "viewport": {"width": 20, "height": 10, "scrollX": 0, "scrollY": 0,
                              "devicePixelRatio": 1}}])

    async def fake_wait(*a, **k):
        return next(seq, None)

    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "CAPTURE_RETRIES", 3)
    cap = asyncio.run(ao._capture_screenshot(ws_send, asyncio.Queue(), None, 5))
    assert cap is not None and cap["image_width"] == 20
    n = sum(1 for m in sends if m.get("type") == "take_screenshot")
    assert n == 3, f"expected 3 take_screenshot re-requests, got {n}"


def test_req578_capture_gives_up_after_max_retries(monkeypatch):
    """All attempts time out -> exactly CAPTURE_RETRIES requests, then None (CAPTURE_EMPTY)."""
    sends = []

    async def ws_send(m):
        sends.append(m)

    async def always_timeout(*a, **k):
        return None

    monkeypatch.setattr(ao, "_wait_for_message", always_timeout)
    monkeypatch.setattr(ao, "CAPTURE_RETRIES", 3)
    cap = asyncio.run(ao._capture_screenshot(ws_send, asyncio.Queue(), None, 5))
    assert cap is None
    n = sum(1 for m in sends if m.get("type") == "take_screenshot")
    assert n == 3, f"expected exactly 3 attempts at the cap, got {n}"


def test_req578_capture_stops_early_on_user_abort(monkeypatch):
    """If the run was aborted by the user, the retry loop stops after the first miss (no
    pointless re-requesting a frame from a run that's ending)."""
    class _Run:
        abort_requested = True

    sends = []

    async def ws_send(m):
        sends.append(m)

    async def always_timeout(*a, **k):
        return None

    monkeypatch.setattr(ao, "_wait_for_message", always_timeout)
    monkeypatch.setattr(ao, "CAPTURE_RETRIES", 3)
    cap = asyncio.run(ao._capture_screenshot(ws_send, asyncio.Queue(), _Run(), 5))
    assert cap is None
    n = sum(1 for m in sends if m.get("type") == "take_screenshot")
    assert n == 1, f"aborted run must stop after the first attempt, got {n}"
