"""REQ-575: the frame-stability gate tolerates a TINY diff (blinking text cursor / caret)
instead of requiring exact pixel equality, so a text-field step settles in ~2 frames rather
than burning the whole frame cap (~13s). _frames_match is the predicate; the gate uses it."""

import asyncio
import base64
import io

import pytest

pytest.importorskip("PIL")
from PIL import Image, ImageDraw  # noqa: E402

import backend.agent_orchestrator as ao  # noqa: E402


def _b64(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _base(w=400, h=300, shade=200):
    return Image.new("L", (w, h), shade)


def _with_caret(base):
    img = base.copy()
    d = ImageDraw.Draw(img)
    d.line((50, 40, 50, 60), fill=0, width=2)  # ~40px of 120000 = 0.03% (a blinking caret)
    return img


def test_req575_identical_frames_match():
    b = _b64(_base())
    assert ao._frames_match(b, b) is True


def test_req575_blinking_caret_diff_settles():
    """A caret-sized diff (well under the fraction tolerance) counts as settled."""
    assert ao._frames_match(_b64(_base()), _b64(_with_caret(_base()))) is True


def test_req575_large_change_not_settled():
    """A real change (half the frame, like a scroll) does NOT settle."""
    moved = _base()
    ImageDraw.Draw(moved).rectangle((0, 0, 400, 150), fill=0)  # 50% of pixels changed
    assert ao._frames_match(_b64(_base()), _b64(moved)) is False


def test_req575_size_change_not_settled():
    assert ao._frames_match(_b64(_base(400, 300)), _b64(_base(400, 320))) is False


def test_req575_empty_inputs_not_settled():
    assert ao._frames_match("", "x") is False
    assert ao._frames_match("x", None) is False


def test_req575_invalid_base64_falls_back_to_exact_equality():
    """Two distinct UNDECODABLE inputs hit the PIL exception block and fall back to exact
    equality -> not settled (they differ). Identical undecodable inputs take the exact fast
    path -> settled. Proves criterion 4 (the fallback safety net works)."""
    assert ao._frames_match("invalid_data_1", "invalid_data_2") is False
    assert ao._frames_match("invalid_same", "invalid_same") is True  # exact fast path


def test_req575_gate_settles_on_blinking_cursor(monkeypatch):
    """The gate settles after 2 frames when consecutive frames differ only by a caret —
    not after the full SCROLL_STABLE_MAX_FRAMES cap."""
    base_b64 = _b64(_base())
    caret_b64 = _b64(_with_caret(_base()))
    frames = iter([base_b64, caret_b64, base_b64, caret_b64, base_b64])  # cursor blink
    calls = {"n": 0}

    async def fake_cap(*a, **k):
        calls["n"] += 1
        return {"b64": next(frames), "image_width": 400, "image_height": 300,
                "viewport_width": 400, "viewport_height": 300, "scroll_x": 0, "scroll_y": 0}

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(ao, "_capture_screenshot", fake_cap)
    monkeypatch.setattr(ao.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(ao, "SCROLL_STABLE_MAX_FRAMES", 8)
    cap = asyncio.run(ao._capture_stable_screenshot(None, None, None, 5))
    assert cap is not None
    assert calls["n"] == 2, f"should settle after 2 frames (caret within tolerance), got {calls['n']}"
