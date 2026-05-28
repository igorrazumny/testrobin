"""REQ-475 — `_summarize_scroll_result` orchestrator-side branching logic.

Pure-Python helper: takes the WS scroll_result payload and returns the
step_actions line used by the REQ-455 done-handler gate (PR 4).  These
tests cover the wheel_dispatched sentinel handling
plus the existing window / container / none branches.
"""

import pytest

from backend.agent_orchestrator import _summarize_scroll_result


class TestSuccess:
    """`changed: true` with a recognized method → 'scrolled:{method}' line."""

    def test_window_scroll_down_with_delta(self):
        result = {"data": {"changed": True, "method": "window", "deltaY": 750}}
        assert _summarize_scroll_result(result, "down") == "scrolled:window dy=750"

    def test_container_scroll_up_with_delta(self):
        result = {"data": {"changed": True, "method": "container", "deltaY": -600}}
        assert _summarize_scroll_result(result, "up") == "scrolled:container dy=-600"

    def test_window_scroll_right_with_dx(self):
        result = {"data": {"changed": True, "method": "window", "deltaX": 800}}
        assert _summarize_scroll_result(result, "right") == "scrolled:window dx=800"

    def test_wheel_with_window_movement(self):
        # Step 3 wheel that DID move window scroll > 4px — verified progress.
        result = {"data": {"changed": True, "method": "wheel", "deltaY": 600}}
        assert _summarize_scroll_result(result, "down") == "scrolled:wheel dy=600"

    def test_missing_delta_field_falls_back(self):
        # If the extension didn't include deltaY/dx, just emit method.
        result = {"data": {"changed": True, "method": "window"}}
        assert _summarize_scroll_result(result, "down") == "scrolled:window"


class TestNoProgressSentinel:
    """`changed: false` OR `method` in {none, wheel_dispatched} → SCROLL_NO_PROGRESS."""

    def test_cascade_exhausted_method_none(self):
        result = {"data": {"changed": False, "method": "none"}}
        assert _summarize_scroll_result(result, "down") == (
            "SCROLL_NO_PROGRESS direction=down method=none"
        )

    def test_wheel_dispatched_window_didnt_move(self):
        # wheel_dispatched is changed:false so the
        # orchestrator's vision diff (PR 4 REQ-455) decides if an internal
        # container moved.  Sentinel fires here.
        result = {"data": {"changed": False, "method": "wheel_dispatched"}}
        assert _summarize_scroll_result(result, "down") == (
            "SCROLL_NO_PROGRESS direction=down method=wheel_dispatched"
        )

    def test_changed_false_with_window_method_treated_as_no_progress(self):
        # Defensive: if extension somehow reports changed:false + method:window,
        # the sentinel still fires (don't trust method alone).
        result = {"data": {"changed": False, "method": "window"}}
        assert _summarize_scroll_result(result, "down") == (
            "SCROLL_NO_PROGRESS direction=down method=window"
        )


class TestTimeout:
    """No result → 'timeout' literal (used by the done-handler gate)."""

    def test_none_returns_timeout(self):
        assert _summarize_scroll_result(None, "down") == "timeout"

    def test_empty_dict_handles_gracefully(self):
        # No 'data' key — defensive parse.
        assert _summarize_scroll_result({}, "down") == (
            "SCROLL_NO_PROGRESS direction=down method=unknown"
        )

    def test_null_data_key(self):
        assert _summarize_scroll_result({"data": None}, "down") == (
            "SCROLL_NO_PROGRESS direction=down method=unknown"
        )


class TestHorizontalDirection:
    """Direction='left' / 'right' emits dx instead of dy."""

    def test_horizontal_uses_deltax(self):
        result = {"data": {"changed": True, "method": "container", "deltaX": -300}}
        assert _summarize_scroll_result(result, "left") == "scrolled:container dx=-300"
