"""REQ-524 — _summarize_scroll_result + _scroll_position_suffix unit tests.

Pure-Python summarisers — no I/O, no async. Verifies the page-position
telemetry suffix (uses correct `pageHeight - viewportHeight`
denominator, matching real-browser scroll semantics).

Real-browser invariants this suite respects:
  - window.scrollY ∈ [0, pageHeight - innerHeight]   (NEVER reaches pageHeight)
  - window.scrollX ∈ [0, pageWidth  - innerWidth]
  - viewportHeight (innerHeight) and viewportWidth (innerWidth) are sent in
    the scroll_result payload by the extension's window-scroll path so the
    backend can compute the correct percentage.

Lessons baked in:
  - Tests use scrollY = pageHeight - viewportHeight for `at_bottom`, NOT
    scrollY == pageHeight (the latter is physically impossible).
  - Tests verify the math behaves correctly when viewportHeight is missing
    (graceful degradation to no suffix) — both for back-compat with old
    extensions and for the REQ-524 container-scroll path that intentionally
    omits dimensions.
"""

from backend.agent_orchestrator import (
    _scroll_position_suffix,
    _summarize_scroll_result,
)


# Realistic page + viewport for use in most tests.
PAGE_H = 3000   # page is 3000px tall
VP_H = 1000     # viewport (innerHeight) is 1000px tall
SCROLL_MAX_Y = PAGE_H - VP_H   # = 2000 — the actual max scrollY in the browser

PAGE_W = 2400
VP_W = 1280
SCROLL_MAX_X = PAGE_W - VP_W   # = 1120


# --------------------------------------------------------------------- #
# _scroll_position_suffix — direct unit                                 #
# --------------------------------------------------------------------- #


class TestPositionSuffixVertical:
    def test_middle_of_page(self):
        # scrollY=1000 out of scrollable=2000 → 50%
        data = {"scrollY": 1000, "pageHeight": PAGE_H, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == " pos=50%"

    def test_quarter_of_page(self):
        # scrollY=500 out of scrollable=2000 → 25%
        data = {"scrollY": 500, "pageHeight": PAGE_H, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == " pos=25%"

    def test_at_top(self):
        data = {"scrollY": 0, "pageHeight": PAGE_H, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == " at_top"

    def test_near_top_clamps_to_at_top(self):
        # scrollY=1 → pct≈0% → clamp to at_top (cleaner signal).
        data = {"scrollY": 1, "pageHeight": PAGE_H, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == " at_top"

    def test_at_bottom_realistic_browser_state(self):
        # The actual max browser scrollY: pageHeight - innerHeight.
        # the previous test used scrollY=pageHeight
        # which can NEVER happen in a real browser.
        data = {"scrollY": SCROLL_MAX_Y, "pageHeight": PAGE_H, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == " at_bottom"

    def test_near_bottom_clamps_to_at_bottom(self):
        # 99% of scrollable should still report at_bottom.
        data = {"scrollY": int(SCROLL_MAX_Y * 0.99),
                "pageHeight": PAGE_H, "viewportHeight": VP_H}
        # 1980 / 2000 = 99% → at_bottom
        assert _scroll_position_suffix(data, "down") == " at_bottom"

    def test_just_past_three_quarters_reports_pct(self):
        # 1600 / 2000 = 80% → pos=80%
        data = {"scrollY": 1600, "pageHeight": PAGE_H, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == " pos=80%"

    def test_up_direction_uses_same_metrics(self):
        # Direction-agnostic — the formula computes position, not movement.
        data = {"scrollY": 1500, "pageHeight": PAGE_H, "viewportHeight": VP_H}
        # 1500 / 2000 = 75%
        assert _scroll_position_suffix(data, "up") == " pos=75%"

    def test_page_smaller_than_viewport_no_suffix(self):
        # pageHeight <= viewportHeight means nothing
        # to scroll. The helper now returns "" (no suffix) instead of
        # " at_top" which contradicted the test name and would have
        # confused the AI on the rare path where the JS cascade fails
        # to short-circuit such pages with SCROLL_NO_PROGRESS.
        data = {"scrollY": 0, "pageHeight": 500, "viewportHeight": 1000}
        assert _scroll_position_suffix(data, "down") == ""

    def test_page_equal_to_viewport_no_suffix(self):
        # Boundary: page == viewport → no scrolling possible.
        data = {"scrollY": 0, "pageHeight": 1000, "viewportHeight": 1000}
        assert _scroll_position_suffix(data, "down") == ""

    def test_page_smaller_than_viewport_horizontal_no_suffix(self):
        data = {"scrollX": 0, "pageWidth": 500, "viewportWidth": 1000}
        assert _scroll_position_suffix(data, "right") == ""

    def test_missing_viewportheight_returns_empty_back_compat(self):
        # Old extension didn't send viewportHeight → graceful degradation.
        data = {"scrollY": 500, "pageHeight": PAGE_H}
        assert _scroll_position_suffix(data, "down") == ""

    def test_missing_pageheight_returns_empty(self):
        data = {"scrollY": 500, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == ""

    def test_zero_pageheight_returns_empty(self):
        data = {"scrollY": 0, "pageHeight": 0, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == ""

    def test_zero_viewportheight_returns_empty(self):
        data = {"scrollY": 0, "pageHeight": PAGE_H, "viewportHeight": 0}
        assert _scroll_position_suffix(data, "down") == ""

    def test_missing_scrolly_returns_empty(self):
        data = {"pageHeight": PAGE_H, "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == ""

    def test_non_numeric_pageheight_returns_empty(self):
        data = {"scrollY": 500, "pageHeight": "tall", "viewportHeight": VP_H}
        assert _scroll_position_suffix(data, "down") == ""


class TestPositionSuffixHorizontal:
    def test_middle(self):
        # 560 / 1120 = 50%
        data = {"scrollX": 560, "pageWidth": PAGE_W, "viewportWidth": VP_W}
        assert _scroll_position_suffix(data, "right") == " pos=50%"

    def test_at_left(self):
        data = {"scrollX": 0, "pageWidth": PAGE_W, "viewportWidth": VP_W}
        assert _scroll_position_suffix(data, "right") == " at_left"

    def test_at_right_realistic_browser_state(self):
        # scrollX maxes at pageWidth - innerWidth, not pageWidth.
        data = {"scrollX": SCROLL_MAX_X, "pageWidth": PAGE_W, "viewportWidth": VP_W}
        assert _scroll_position_suffix(data, "left") == " at_right"

    def test_left_direction_uses_same_metrics(self):
        # 840 / 1120 = 75%
        data = {"scrollX": 840, "pageWidth": PAGE_W, "viewportWidth": VP_W}
        assert _scroll_position_suffix(data, "left") == " pos=75%"

    def test_missing_viewportwidth_returns_empty(self):
        data = {"scrollX": 500, "pageWidth": PAGE_W}
        assert _scroll_position_suffix(data, "right") == ""

    def test_missing_pagewidth_returns_empty(self):
        data = {"scrollX": 500, "viewportWidth": VP_W}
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
        # scrollY=800 out of scrollable=2000 → 40%
        result = {
            "data": {
                "changed": True, "method": "window",
                "deltaY": 800, "scrollY": 800,
                "pageHeight": PAGE_H, "pageWidth": PAGE_W,
                "viewportHeight": VP_H, "viewportWidth": VP_W,
                "scrollX": 0,
            }
        }
        assert _summarize_scroll_result(result, "down") == (
            "scrolled:window dy=800 pos=40%"
        )

    def test_window_snap_at_bottom_realistic_state(self):
        # REQ-524 C snap path: extension sets scrollY = SCROLL_MAX_Y
        # (NOT pageHeight) because that's the actual browser maximum.
        result = {
            "data": {
                "changed": True, "method": "window-snap",
                "deltaY": 200, "scrollY": SCROLL_MAX_Y,
                "pageHeight": PAGE_H, "pageWidth": PAGE_W,
                "viewportHeight": VP_H, "viewportWidth": VP_W,
                "scrollX": 0,
            }
        }
        assert _summarize_scroll_result(result, "down") == (
            "scrolled:window-snap dy=200 at_bottom"
        )

    def test_window_snap_at_right_horizontal_mirror(self):
        # REQ-524: horizontal snap was missing from the
        # summarize matrix even though the suffix helper covered it.
        # Mirrors test_window_snap_at_bottom_realistic_state in the
        # horizontal direction so the integration is locked end-to-end.
        result = {
            "data": {
                "changed": True, "method": "window-snap",
                "deltaX": 100, "scrollX": SCROLL_MAX_X,
                "pageHeight": 768, "pageWidth": PAGE_W,
                "viewportHeight": 600, "viewportWidth": VP_W,
                "scrollY": 0,
            }
        }
        assert _summarize_scroll_result(result, "right") == (
            "scrolled:window-snap dx=100 at_right"
        )

    def test_container_scroll_no_position_suffix(self):
        # REQ-524 A: container scrolls intentionally
        # omit pageHeight/viewportHeight so the backend gracefully degrades
        # to no suffix (avoids the misleading "container scrolled but the
        # window didn't, so pos=0% / at_top" report).
        result = {
            "data": {
                "changed": True, "method": "container",
                "containerTag": "DIV", "containerProbe": "modal-body",
                "deltaY": 600, "scrollY": 0, "scrollX": 0,
                # NO pageHeight / pageWidth / viewport* — intentionally omitted.
            }
        }
        assert _summarize_scroll_result(result, "down") == "scrolled:container dy=600"

    def test_back_compat_no_dimensions_at_all(self):
        # Pre-REQ-524 extension that hasn't been reloaded yet sends the
        # original window-scroll payload with no dimension keys. The
        # summary still parses cleanly; just no pos suffix.
        result = {
            "data": {
                "changed": True, "method": "window",
                "deltaY": 800, "scrollY": 800,
                "scrollX": 0,
            }
        }
        assert _summarize_scroll_result(result, "down") == "scrolled:window dy=800"

    def test_horizontal_with_full_telemetry(self):
        # 280 / 1120 = 25%
        result = {
            "data": {
                "changed": True, "method": "window",
                "deltaX": 280, "scrollX": 280,
                "pageWidth": PAGE_W, "pageHeight": 768,
                "viewportWidth": VP_W, "viewportHeight": 600,
                "scrollY": 0,
            }
        }
        assert _summarize_scroll_result(result, "right") == (
            "scrolled:window dx=280 pos=25%"
        )

    def test_no_delta_in_payload_with_dimensions(self):
        # Degraded payload missing delta but with dimensions: head omits
        # dy=N, suffix still emits.
        result = {
            "data": {
                "changed": True, "method": "window",
                "scrollY": 1000, "pageHeight": PAGE_H,
                "viewportHeight": VP_H, "viewportWidth": VP_W,
                "pageWidth": PAGE_W, "scrollX": 0,
            }
        }
        assert _summarize_scroll_result(result, "down") == "scrolled:window pos=50%"
