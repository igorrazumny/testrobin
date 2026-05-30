"""REQ-524 — _summarize_scroll_result + _scroll_position_suffix unit tests.

Pure-Python summarisers — no I/O, no async. Verifies the page-position
telemetry suffix added by REQ-524 A (pos=N%, at_top, at_bottom, at_left,
at_right) and back-compat with pre-REQ-524 payloads that don't include
pageHeight/pageWidth.
"""

from backend.agent_orchestrator import (
    _scroll_position_suffix,
    _summarize_scroll_result,
)


# --------------------------------------------------------------------- #
# _scroll_position_suffix — direct unit                                 #
# --------------------------------------------------------------------- #


class TestPositionSuffixVertical:
    def test_middle_of_page(self):
        data = {"scrollY": 500, "pageHeight": 2000}
        assert _scroll_position_suffix(data, "down") == " pos=25%"

    def test_at_top(self):
        # scrollY == 0 (exact top)
        data = {"scrollY": 0, "pageHeight": 3000}
        assert _scroll_position_suffix(data, "down") == " at_top"

    def test_near_top_clamps_to_at_top(self):
        # scrollY=1 → pct=0% → clamp to at_top (cleaner signal than pos=0%).
        data = {"scrollY": 1, "pageHeight": 3000}
        assert _scroll_position_suffix(data, "down") == " at_top"

    def test_at_bottom(self):
        data = {"scrollY": 3000, "pageHeight": 3000}
        assert _scroll_position_suffix(data, "down") == " at_bottom"

    def test_near_bottom_clamps_to_at_bottom(self):
        # pct=99% → clamp to at_bottom (cleaner than pos=99%).
        data = {"scrollY": 2970, "pageHeight": 3000}
        assert _scroll_position_suffix(data, "down") == " at_bottom"

    def test_up_direction_uses_same_metrics(self):
        data = {"scrollY": 1500, "pageHeight": 2000}
        assert _scroll_position_suffix(data, "up") == " pos=75%"

    def test_missing_pageheight_returns_empty(self):
        # Back-compat: pre-REQ-524 extension that didn't send pageHeight.
        data = {"scrollY": 500}
        assert _scroll_position_suffix(data, "down") == ""

    def test_zero_pageheight_returns_empty(self):
        data = {"scrollY": 0, "pageHeight": 0}
        assert _scroll_position_suffix(data, "down") == ""

    def test_missing_scrolly_returns_empty(self):
        data = {"pageHeight": 2000}
        assert _scroll_position_suffix(data, "down") == ""

    def test_non_numeric_pageheight_returns_empty(self):
        data = {"scrollY": 500, "pageHeight": "tall"}
        assert _scroll_position_suffix(data, "down") == ""


class TestPositionSuffixHorizontal:
    def test_middle(self):
        data = {"scrollX": 500, "pageWidth": 2000}
        assert _scroll_position_suffix(data, "right") == " pos=25%"

    def test_at_left(self):
        data = {"scrollX": 0, "pageWidth": 3000}
        assert _scroll_position_suffix(data, "right") == " at_left"

    def test_at_right(self):
        data = {"scrollX": 3000, "pageWidth": 3000}
        assert _scroll_position_suffix(data, "left") == " at_right"

    def test_left_direction_uses_same_metrics(self):
        data = {"scrollX": 1500, "pageWidth": 2000}
        assert _scroll_position_suffix(data, "left") == " pos=75%"

    def test_missing_pagewidth_returns_empty(self):
        data = {"scrollX": 500}
        assert _scroll_position_suffix(data, "right") == ""


# --------------------------------------------------------------------- #
# _summarize_scroll_result — end-to-end format                          #
# --------------------------------------------------------------------- #


class TestSummarizeScrollResult:
    def test_timeout_when_result_is_none(self):
        assert _summarize_scroll_result(None, "down") == "timeout"

    def test_no_progress_when_changed_false(self):
        result = {"data": {"changed": False, "method": "none"}}
        assert _summarize_scroll_result(result, "down") == (
            "SCROLL_NO_PROGRESS direction=down method=none"
        )

    def test_wheel_dispatched_treated_as_no_progress(self):
        result = {"data": {"changed": True, "method": "wheel_dispatched"}}
        assert _summarize_scroll_result(result, "down") == (
            "SCROLL_NO_PROGRESS direction=down method=wheel_dispatched"
        )

    def test_window_with_full_telemetry(self):
        result = {
            "data": {
                "changed": True, "method": "window",
                "deltaY": 800, "scrollY": 800,
                "pageHeight": 2000, "pageWidth": 1280,
                "scrollX": 0,
            }
        }
        # 800 / max(1, 2000-1) = 40.02% → 40%
        assert _summarize_scroll_result(result, "down") == (
            "scrolled:window dy=800 pos=40%"
        )

    def test_window_snap_at_bottom(self):
        # REQ-524 C: snap-to-end sets method="window-snap" and the
        # AI receives the at_bottom semantic suffix.
        result = {
            "data": {
                "changed": True, "method": "window-snap",
                "deltaY": 300, "scrollY": 3000,
                "pageHeight": 3000, "pageWidth": 1280,
                "scrollX": 0,
            }
        }
        assert _summarize_scroll_result(result, "down") == (
            "scrolled:window-snap dy=300 at_bottom"
        )

    def test_container_with_telemetry(self):
        result = {
            "data": {
                "changed": True, "method": "container",
                "deltaY": 600, "scrollY": 600,
                "pageHeight": 2400, "pageWidth": 1280,
                "scrollX": 0,
            }
        }
        # 600 / 2399 → 25%
        assert _summarize_scroll_result(result, "down") == (
            "scrolled:container dy=600 pos=25%"
        )

    def test_back_compat_no_pageheight(self):
        # Pre-REQ-524 extension (v0.1.0.19 and earlier) doesn't send
        # pageHeight. Summary still parses cleanly; just no pos suffix.
        result = {
            "data": {
                "changed": True, "method": "window",
                "deltaY": 800, "scrollY": 800,
                "scrollX": 0,
            }
        }
        assert _summarize_scroll_result(result, "down") == "scrolled:window dy=800"

    def test_horizontal_with_telemetry(self):
        result = {
            "data": {
                "changed": True, "method": "window",
                "deltaX": 500, "scrollX": 500,
                "pageWidth": 2000, "pageHeight": 768,
                "scrollY": 0,
            }
        }
        # 500 / 1999 → 25%
        assert _summarize_scroll_result(result, "right") == (
            "scrolled:window dx=500 pos=25%"
        )

    def test_no_delta_in_payload(self):
        # Some old payloads might omit delta. Format degrades gracefully.
        result = {
            "data": {
                "changed": True, "method": "window",
                "scrollY": 1500, "pageHeight": 3000,
                "scrollX": 0, "pageWidth": 1280,
            }
        }
        assert _summarize_scroll_result(result, "down") == "scrolled:window pos=50%"
