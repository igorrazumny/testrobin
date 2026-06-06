"""REQ-549 tests — AI-driven incremental continuous-grid grounder.

Covers the locked mechanics: dict-by-scrollY tile store + yo-yo dedup, floor+offset
row anchoring, current_live_scrollY reposition (directional, no reset-to-top),
full-viewport tiles (no strip crop), the modal/overlay vision guard, and the
REQ-542 refine hand-off — plus the fail-loud paths (no silent truncation).
"""
import asyncio
import io
import re

import pytest
from PIL import Image

from backend import generic_grounding as gg
from backend.generic_grounding import ScrollOutcome
from backend.grid_render import col_label_to_index, format_skip_cell

_FPC = gg.DEFAULTS["fine_per_coarse"]   # Import (not hardcode) so harness tracks the config


def _png(w=240, h=260, color="white") -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (w, h), color).save(b, "PNG")
    return b.getvalue()


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _is_zoom(msgs) -> bool:
    # The model is called for BOTH the Level-1 nav and the Level-2 refine. Fakes route on these
    # STABLE prompt markers (match the SPECIFIC opening phrases, not a bare "ZOOMED", so
    # a future nav prompt mentioning "zoom" can't be misrouted). REQ-552 zoom opens "This is a
    # ZOOMED close-up"; REQ-556 refine opens "This is a ZOOMED, finer view".
    s = str(msgs)
    return "ZOOMED close-up" in s or "ZOOMED, finer view" in s


def _skip_reply_for(cell_str: str) -> str:
    """REQ-552: build a valid skip-cell zoom reply targeting the CENTER of the Level-1
    cell the nav picked (e.g. 'C5' -> col 2, global row 4 (0-based) -> 'X22Y42'). The
    sub-offset _FPC//2 lands mid-cell, in-range for the ±cell zoom crop."""
    m = re.search(r"([A-Z]+)\s*([0-9]+)", cell_str)
    col = col_label_to_index(m.group(1))
    grow0 = int(m.group(2)) - 1                      # nav row is 1-based global
    return format_skip_cell(col, _FPC // 2, grow0, _FPC // 2)


# small cfg so caps are cheap to hit; geometry: 240x260, 12 cols x 13 rows -> 20px cells
CFG = {"coarse_cols": 12, "coarse_rows": 13, "max_nav": 4, "dedup_epsilon_px": 8}


class _Harness:
    """Scriptable capture/scroll/model fakes sharing a scrollY (mechanic 8: the model
    call serves both the Level-1 nav and the Level-2 zoom; no separate refiner)."""
    def __init__(self, replies, *, sy0=0, sy_none=False, step_px=130,
                 zoom_reply=None, no_move=False):
        self.sy = sy0
        self.sy_none = sy_none
        self.step_px = step_px
        # REQ-552: None -> auto-build a geometry-correct skip cell from the picked nav
        # cell; an explicit string overrides (for the format/NONE-retry tests).
        self.zoom_reply = zoom_reply
        self.no_move = no_move
        self.replies = list(replies)
        self._last_cell = None             # last CELL the nav served (for the auto zoom reply)
        self.model_calls = 0
        self.nav_calls = 0
        self.zoom_calls = 0
        self.scroll_calls = 0
        self.directions = []

    async def capture(self):
        return _png(), (None if self.sy_none else self.sy)

    async def scroll(self, direction):
        self.scroll_calls += 1
        self.directions.append(direction)
        if self.no_move:
            return ScrollOutcome(method="none", dx=0, dy=0, scroll_y=self.sy)
        self.sy += self.step_px if direction == "down" else -self.step_px
        return ScrollOutcome(method="window", dx=0,
                             dy=self.step_px if direction == "down" else -self.step_px,
                             scroll_y=self.sy)

    async def call_model(self, msgs):
        # mechanic 8: the model is called for BOTH the Level-1 nav decision and the
        # Level-2 zoom. Route by the zoom prompt marker so nav replies stay scripted.
        self.model_calls += 1
        if _is_zoom(msgs):
            self.zoom_calls += 1
            if self.zoom_reply is not None:
                return self.zoom_reply
            return _skip_reply_for(self._last_cell) if self._last_cell else "NONE"
        r = self.replies[min(self.nav_calls, len(self.replies) - 1)]
        self.nav_calls += 1
        cell = re.search(r'"cell"\s*:\s*"([A-Z]+[0-9]+)"', r) or re.search(r"\b([A-Z][0-9]+)\b", r)
        if cell:
            self._last_cell = cell.group(1)
        return r


def _ground(h):
    return _run(gg.ground_target(h.capture, h.scroll, h.call_model,
                                 "the Rarely checkbox", cfg=CFG))


# ── parse_nav ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,overlay,action,cell", [
    ('{"overlay": false, "action": "CELL", "cell": "C11"}', False, "CELL", (2, 11)),
    ('{"overlay":true,"action":"CELL","cell":"D7"}', True, "CELL", (3, 7)),
    ('{"overlay": false, "action": "SCROLL_UP"}', False, "SCROLL_UP", None),
    ('chatty: I will SCROLL_DOWN now', False, "SCROLL_DOWN", None),
    ('{"action":"NOT_VISIBLE"}', False, "NOT_VISIBLE", None),
    ('AMBIGUOUS', False, "AMBIGUOUS", None),
    ('just C5 then', False, "CELL", (2, 5)),          # bare cell -> CELL
])
def test_parse_nav_variants(text, overlay, action, cell):
    nav = gg.parse_nav(text, 12, 1, 20)
    assert nav is not None
    assert nav.overlay is overlay
    assert nav.action == action
    assert nav.cell == cell


def test_parse_nav_junk_is_none():
    assert gg.parse_nav("zzz nonsense", 12, 1, 20) is None
    assert gg.parse_nav("", 12, 1, 20) is None


def test_parse_nav_chain_of_thought_cell_beats_scroll_mention():
    # Prose reasoning that MENTIONS a scroll but CHOOSES a cell must
    # ground the cell, not scroll. (No JSON -> prose fallback, cell wins.)
    nav = gg.parse_nav("I considered SCROLL_DOWN but the target is at C5", 12, 1, 20)
    assert nav.action == "CELL" and nav.cell == (2, 5)


def test_parse_nav_json_scroll_action_not_misread_as_cell():
    # A JSON SCROLL decision with an incidental number in prose must stay SCROLL.
    nav = gg.parse_nav('{"action":"SCROLL_DOWN"} (about 3 rows)', 12, 1, 20)
    assert nav.action == "SCROLL_DOWN" and nav.cell is None


def test_parse_nav_out_of_range_cell_degrades_to_ambiguous():
    # row 99 is outside the shown 1-20 range -> cell rejected -> CELL claim degrades
    nav = gg.parse_nav('{"action":"CELL","cell":"C99"}', 12, 1, 20)
    assert nav.action == "AMBIGUOUS"
    assert nav.cell is None


def test_parse_nav_prose_modal_keyword_guards_scroll():
    # A chatty (no-JSON) reply that names a modal AND suggests scrolling
    # must set overlay so the loop treats it as the overlay-guard case (fail loud)
    # instead of scrolling the background behind the modal.
    nav = gg.parse_nav("There's a modal dialog; I think I should SCROLL_DOWN", 12, 1, 20)
    assert nav is not None and nav.overlay is True and nav.action == "SCROLL_DOWN"


def test_scroll_y_from_capture_reads_nested_viewport():
    # Live-retest bug 2026-06-04: screenshot_result nests scrollY at data.viewport.scrollY
    # (content.js/background.js), but the orchestrator read top-level d['scrollY'] -> None
    # -> first-frame anchor fail-loud aborted step 3. Lock the real payload shape.
    assert gg.scroll_y_from_capture({"screenshot": "x", "viewport": {"scrollY": 850}}) == 850
    assert gg.scroll_y_from_capture({"viewport": {"scrollY": 0}}) == 0        # top of page
    assert gg.scroll_y_from_capture({"viewport": {}}) is None                  # genuinely absent
    assert gg.scroll_y_from_capture({"scrollY": 42}) == 42                     # defensive fallback
    assert gg.scroll_y_from_capture(None) is None


@pytest.mark.parametrize("raw,expected", [
    (123, 123), (123.0, 123), ("00123", 123), (None, None),
    ("123.0", None), ("abc", None), ({}, None),
])
def test_coerce_scroll_y(raw, expected):
    # The orchestrator's scrollY coercion, unit-tested here (orchestrator
    # module isn't collectable in CI).
    assert gg.coerce_scroll_y(raw) == expected


# ── _grid_tile anchoring (floor) ─────────────────────────────────────────────

def test_grid_tile_floor_anchors_labels_to_scrollY():
    # Use scroll_y=270 so floor and round DIFFER and the test actually
    # locks the mechanic: 270/20 = 13.5 -> floor=13 (top label 14), round=14 (which
    # would give top label 15). Asserting 14 fails if anyone reverts floor->round.
    g, top, bottom = gg._grid_tile(_png(), 12, 13, 20.0, 270, 1568, 1_150_000)
    assert top == 14              # floor(270/20)=13 -> +1; round() would give 15
    assert bottom == 14 + 13      # frac>0 -> offset path paints one extra partial band


def test_offset_grid_grounds_correct_row_when_offset_over_half_cell():
    # Mechanic 8: a tile starting mid-cell (frac=11 > cell_h/2=10) must still
    # ground the row the model picked — no off-by-one. Level-1 picks C5; the Level-2 zoom
    # centers on that cell, so the click lands within ONE cell of row 5's center
    # (abs-Y 90), i.e. NOT off by a whole row.
    sy = 11   # cell_h=20 -> base_row=0, frac=11 (> half a cell)

    async def capture():
        return _png(), sy

    async def scroll(_d):
        return ScrollOutcome(method="window", dx=0, dy=130, scroll_y=sy + 130)

    async def call_model(msgs):
        # REQ-552: zoom reply is a skip cell at C5's center -> col2/sub2, global row4/sub2.
        return "X22Y42" if _is_zoom(msgs) else '{"overlay":false,"action":"CELL","cell":"C5"}'

    res = _run(gg.ground_target(capture, scroll, call_model, "x", cfg=CFG))
    assert res.ok
    # REQ-552 EXACT skip-zoom geometry. C5 -> cell center (vx=50, vy=79); zoom crop ±1.5
    # cells = [20,80]x[49,109] (60x60). Coarse span: col_lo=1 ncc=3, row_lo=3 nrc=3; fpc=4
    # -> 12x12 fine cells of 5px. X22Y42 = col_coarse2/sub2, row_coarse4/sub2 ->
    # fcol=(2-1)*4+2=6, frow=(4-3)*4+2=6 -> center (32.5,32.5) -> frame (20+32, 49+32).
    assert res.pixel == (52, 81)


def test_reposition_bottom_boundary_scrolls_down_not_up():
    # target exactly at cur+vh must scroll DOWN (the `>=` branch), not yo-yo
    # up. Direct _reposition_to check at the boundary.
    state = {"sy": 0}
    dirs = []

    async def capture():
        return _png(), state["sy"]

    async def scroll(d):
        dirs.append(d)
        state["sy"] += 130 if d == "down" else -130
        return ScrollOutcome(method="window", dx=0,
                             dy=(130 if d == "down" else -130), scroll_y=state["sy"])

    reached, cur, frame, budget = _run(
        gg._reposition_to(scroll, capture, 260.0, 260, 0, 8, 4, []))
    assert reached and dirs and dirs[0] == "down"


def test_grid_tile_bottom_label_matches_painted_bands():
    # bottom_label must equal the LAST band render_grid paints.
    # frac==0 -> default path paints exactly crows bands (labels 1..13).
    _, top0, bot0 = gg._grid_tile(_png(), 12, 13, 20.0, 0, 1568, 1_150_000)
    assert (top0, bot0) == (1, 13)
    # frac>0 -> offset path paints one extra partial bottom band (labels 1..14).
    _, topn, botn = gg._grid_tile(_png(), 12, 13, 20.0, 10, 1568, 1_150_000)
    assert (topn, botn) == (1, 14)


# ── ground_target: in-view / no scroll (modal & visible case) ────────────────

def test_ground_in_current_view_does_not_scroll():
    # cell C13 -> abs_y=(13-0.5)*20=250 < 260 -> already in the current view
    h = _Harness(['{"overlay":false,"action":"CELL","cell":"C13"}'])
    res = _ground(h)
    assert res.ok and res.pixel is not None
    assert h.scroll_calls == 0          # NEVER scrolled — the modal/visible win
    assert h.zoom_calls == 1            # mechanic 8: one Level-2 grid zoom for the click


def test_overlay_grounds_current_view_without_scrolling():
    h = _Harness(['{"overlay":true,"action":"CELL","cell":"C13"}'])
    res = _ground(h)
    assert res.ok
    assert h.scroll_calls == 0          # overlay suppresses page scroll


def test_overlay_with_scroll_request_fails_loud():
    # overlay active but target below the modal fold -> must NOT scroll the page
    h = _Harness(['{"overlay":true,"action":"SCROLL_DOWN"}'])
    res = _ground(h)
    assert not res.ok and res.fail and "internal-modal" in res.fail
    assert h.scroll_calls == 0


# ── ground_target: scroll then ground (reposition) ───────────────────────────

def test_scroll_down_then_cell_repositions_and_grounds():
    h = _Harness(['{"overlay":false,"action":"SCROLL_DOWN"}',
                  '{"overlay":false,"action":"CELL","cell":"C20"}'])
    res = _ground(h)
    assert res.ok and res.pixel is not None
    assert "down" in h.directions


def test_reposition_keys_off_current_live_not_tile0():
    # Scroll DOWN (live view moves to 130; tile@0 becomes stale), then the
    # model picks a cell from the STALE upper tile (row 2). Reposition must scroll UP
    # from the CURRENT live position (130) to reach it — proving it keys off
    # current_live_scrollY, NOT tile 0 / a reset-to-top.
    h = _Harness(['{"overlay":false,"action":"SCROLL_DOWN"}',
                  '{"overlay":false,"action":"CELL","cell":"C2"}'])
    res = _ground(h)
    assert res.ok
    assert h.directions == ["down", "up"]      # up is only correct from current_live=130


def test_extract_json_prefers_decision_over_example():
    # An example dict before the real decision must not hijack parsing.
    reply = 'The format is {"example":"C5"}. My decision: {"action":"CELL","cell":"D7"}'
    nav = gg.parse_nav(reply, 12, 1, 20)
    assert nav.action == "CELL" and nav.cell == (3, 7)


def test_scroll_up_then_cell_grounds_matrix_header_case():
    # start mid-page (sy=260); model scrolls UP to sy=130, then grounds a cell that
    # is now in view. After the up-scroll the shown rows are 7..27, so C8 is valid.
    h = _Harness(['{"overlay":false,"action":"SCROLL_UP"}',
                  '{"overlay":false,"action":"CELL","cell":"C8"}'], sy0=260)
    res = _ground(h)
    assert res.ok
    assert h.directions and h.directions[0] == "up"


# ── fail-loud paths (no silent truncation) ───────────────────────────────────

def test_scroll_no_change_circuit_breaks():
    h = _Harness(['{"overlay":false,"action":"SCROLL_DOWN"}'], no_move=True)
    res = _ground(h)
    assert not res.ok and res.fail and "did not change scrollY" in res.fail


def test_not_visible_abstains():
    h = _Harness(['{"action":"NOT_VISIBLE"}'])
    res = _ground(h)
    assert res.abstain == "NOT_VISIBLE" and not res.ok


def test_overlay_not_visible_fails_loud():
    # Modal active + target not in it -> below the modal fold -> fail loud,
    # NOT a plain abstain (must not page-scroll behind the modal).
    h = _Harness(['{"overlay":true,"action":"NOT_VISIBLE"}'])
    res = _ground(h)
    assert not res.ok and res.abstain is None
    assert res.fail and "modal" in res.fail
    assert h.scroll_calls == 0


def test_bottom_of_page_start_scrolls_up_to_ground():
    # Explicit bottom-of-page start. sy=520; model scrolls UP twice to
    # bring an upper cell into view, then grounds it.
    h = _Harness(['{"overlay":false,"action":"SCROLL_UP"}',
                  '{"overlay":false,"action":"SCROLL_UP"}',
                  '{"overlay":false,"action":"CELL","cell":"C14"}'], sy0=520)
    res = _ground(h)
    assert res.ok
    assert h.directions[:2] == ["up", "up"]


def test_ambiguous_fails_loud():
    h = _Harness(['{"action":"AMBIGUOUS"}'])
    res = _ground(h)
    assert not res.ok and res.fail and "AMBIGUOUS" in res.fail


def test_unparseable_nav_fails_loud_after_retries():
    # REQ-549 mechanic 7: junk on EVERY attempt -> re-ask/clarify exhausted -> fail loud.
    h = _Harness(['total nonsense zzz'])
    res = _ground(h)
    assert not res.ok and res.fail and "unparseable" in res.fail
    assert h.model_calls == CFG.get("max_parse_retries", 2) + 1   # initial + retries


def test_ask_nav_plain_retry_before_clarify():
    # Attempt 0 = initial, attempt 1 = PLAIN retry (same prompt), attempt 2 =
    # clarify (echoes the bad reply). Junk twice then valid exercises all three.
    seen = []
    replies = iter(['junk0', 'junk1', '{"overlay":false,"action":"CELL","cell":"C13"}'])

    async def capture():
        return _png(), 0

    async def scroll(_d):
        return ScrollOutcome(method="window", dx=0, dy=130, scroll_y=130)

    async def call_model(msgs):
        seen.append(msgs)
        if _is_zoom(msgs):
            return "X22Y122"        # REQ-552: valid skip cell on the located C13 cell
        return next(replies)

    res = _run(gg.ground_target(capture, scroll, call_model, "x", cfg=CFG))
    assert res.ok
    assert "not in the required format" not in str(seen[0])     # initial
    assert "not in the required format" not in str(seen[1])     # PLAIN retry
    assert "not in the required format" in str(seen[2])         # clarify


def test_unparseable_reply_retries_then_succeeds():
    # REQ-549 mechanic 7: first reply is junk, the clarify retry returns valid JSON ->
    # grounds instead of failing loud on the first junk.
    h = _Harness(['I am confused, no JSON here',
                  '{"overlay":false,"action":"CELL","cell":"C13"}'])
    res = _ground(h)
    assert res.ok and res.pixel is not None
    assert h.nav_calls == 2                         # junk -> retry -> valid (then a zoom call)


def test_discovery_scroll_budget_fails_loud():
    # always-scroll-down never grounds -> spends the whole shared budget -> fail loud
    h = _Harness(['{"overlay":false,"action":"SCROLL_DOWN"}'])
    res = _ground(h)
    assert not res.ok and res.fail and "exhausted" in res.fail
    assert h.scroll_calls == CFG["max_nav"]      # exactly max_nav scrolls, no more


def test_shared_scroll_budget_spans_discovery_and_reposition():
    # max_nav is a SHARED TOTAL. With max_nav=1, discovery spends
    # the one scroll, so reposition has 0 left and fails loud — under a per-phase
    # budget reposition would still have 1 and could reach the target.
    cfg = {**CFG, "max_nav": 1}
    h = _Harness(['{"overlay":false,"action":"SCROLL_DOWN"}',
                  '{"overlay":false,"action":"CELL","cell":"C20"}'])
    res = _run(gg.ground_target(h.capture, h.scroll, h.call_model, "x", cfg=cfg))
    assert not res.ok and res.fail and "budget" in res.fail
    assert h.scroll_calls == 1                   # the single shared scroll spent in discovery


def test_zoom_cannot_see_target_fails_loud():
    # mechanic 8: the Level-2 zoom model replies NONE (can't see it) -> fail loud.
    h = _Harness(['{"overlay":false,"action":"CELL","cell":"C13"}'], zoom_reply="NONE")
    res = _ground(h)
    assert not res.ok and res.fail and "fine cell" in res.fail


@pytest.mark.parametrize("bad", ["Z99", "C99"])     # Z99 = col out of range; C99 = ROW out
def test_zoom_out_of_range_cell_fails_loud(bad):
    # zoom names a cell outside the fine grid -> parse_answer rejects BOTH
    # out-of-range columns AND rows -> fail loud (never a pixel outside the crop).
    h = _Harness(['{"overlay":false,"action":"CELL","cell":"C13"}'], zoom_reply=bad)
    res = _ground(h)
    assert not res.ok and res.fail and "fine cell" in res.fail


def test_zoom_edge_clamped_crop_maps_correctly():
    # REQ-552: a target near the LEFT edge clamps the crop to x=0 (asymmetric). Verify the
    # skip-fine-cell pixel still maps correctly and stays in-frame. vx=5, half=1.5*20=30 ->
    # cx0=0, cx1=35, cy0=100, cy1=160 (35x60 crop). col_lo=0 ncc=2, row_lo=5 nrc=3; fpc=4
    # -> 8x12 fine (cw=35/8=4.375, ch=5). X0Y50 (top-left fine cell) center (2.19,2.5) ->
    # frame (0+2, 100+2).
    res = gg.GroundedClick()
    async def call_model(_m):
        return "X0Y50"
    out = _run(gg._zoom_refine(call_model, _png(240, 260), 5, 130, 20.0, 20.0,
                               "x", res, CFG))
    assert out.ok and out.pixel == (2, 102)
    assert 0 <= out.pixel[0] < 240 and 0 <= out.pixel[1] < 260


# ── yo-yo dedup + scrollY-None fallback ──────────────────────────────────────

def test_yoyo_scroll_dedup_still_grounds():
    # down (0->130), up (130->0 == existing tile, dedup), then ground
    h = _Harness(['{"overlay":false,"action":"SCROLL_DOWN"}',
                  '{"overlay":false,"action":"SCROLL_UP"}',
                  '{"overlay":false,"action":"CELL","cell":"C5"}'])
    res = _ground(h)
    assert res.ok
    assert h.directions == ["down", "up"]


def test_missing_first_scrollY_fails_loud():
    # No scrollY on the FIRST capture -> can't anchor the absolute grid ->
    # fail loud (defaulting to 0 would mis-anchor every label = silent wrong clicks).
    h = _Harness(['{"overlay":false,"action":"CELL","cell":"C13"}'], sy_none=True)
    res = _ground(h)
    assert not res.ok and res.fail and "anchor" in res.fail


def test_parse_nav_string_false_overlay_is_false():
    # LLMs emit stringly-typed booleans; "false" must not arm the guard.
    nav = gg.parse_nav('{"overlay":"false","action":"SCROLL_DOWN"}', 12, 1, 20)
    assert nav is not None and nav.overlay is False
    nav2 = gg.parse_nav('{"overlay":"true","action":"SCROLL_DOWN"}', 12, 1, 20)
    assert nav2.overlay is True


def test_mid_nav_missing_scrollY_warns_drift():
    # scrollY present at start but ABSENT on a later scroll capture ->
    # dy-delta fallback must emit the loud drift warning.
    state = {"sy": 0, "n": 0}

    async def capture():
        state["n"] += 1
        return _png(), (state["sy"] if state["n"] == 1 else None)   # first ok, later None

    async def scroll(direction):
        state["sy"] += 130
        return ScrollOutcome(method="window", dx=0, dy=130, scroll_y=state["sy"])

    replies = iter(['{"action":"SCROLL_DOWN"}', '{"action":"CELL","cell":"C20"}'])

    async def call_model(msgs):
        return "F6" if _is_zoom(msgs) else next(replies)

    res = _run(gg.ground_target(capture, scroll, call_model, "x", cfg=CFG))
    assert any("drift" in t for t in res.trace)


# ── scroll_outcome_from_result (retained) ────────────────────────────────────

def test_scroll_outcome_from_result_window():
    o = gg.scroll_outcome_from_result({"method": "window", "deltaY": 120, "scrollY": 120})
    assert o.window_moved and o.dy == 120 and o.scroll_y == 120


def test_scroll_outcome_from_result_none_is_static():
    o = gg.scroll_outcome_from_result(None)
    assert o.method == "none" and not o.window_moved and o.scroll_y is None


def test_scroll_outcome_unwraps_data_envelope():
    o = gg.scroll_outcome_from_result({"data": {"method": "container", "deltaY": 5}})
    assert o.method == "container" and o.dy == 5 and not o.window_moved


# ── REQ-552: skip-numbered zoom with carried-label gutters ───────────────────

def test_zoom_prompt_mentions_gutters_and_skip_format():
    from backend.generic_grounding import _zoom_messages
    msgs = _zoom_messages(Image.new("RGB", (120, 120), "white"), "the Rarely checkbox in DRA")
    txt = str(msgs)
    assert "LEFT gutter" in txt and "TOP gutter" in txt          # carried labels
    assert "X<n>" in txt and "Y<n>" in txt                       # skip-number axes
    assert "TOP and BOTTOM" in txt and "LEFT\n" not in txt       # 4-side axis hint
    assert "X72Y113" in txt                                      # example token


def test_zoom_carries_gutters_into_model_image():
    # A non-edge target -> the model image must be LARGER than the bare gridded crop,
    # proving the row-label (left) and column-header (top) gutters were pasted in.
    sizes = {}

    async def call_model(msgs):
        # Traverse the message dict (don't regex a stringified dict).
        import base64
        url = msgs[0]["content"][1]["image_url"]["url"]
        img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
        sizes["w"], sizes["h"] = img.size
        return "X22Y62"                                          # valid for the center crop

    res = gg.GroundedClick()
    out = _run(gg._zoom_refine(call_model, _png(240, 260), 50, 130, 20.0, 20.0,
                               "x", res, CFG, fsy=0))
    # crop 60x60 -> gridded padded 112x112; left gutter (w=20) + top gutter (h=100) added.
    assert out.ok
    assert sizes["w"] > 112 and sizes["h"] > 112


def test_zoom_dark_theme_left_gutter_warns():
    # When the left strip has no useful trim (here: all dark, simulating a dark
    # theme where bg=235 masks everything), the fallback must TRACE a loud WARN rather than
    # silently degrading to the unbounded-gutter bug.
    frame = Image.new("RGB", (240, 260), "white")
    for x in range(0, 100):                                      # left region all dark
        for y in range(0, 260):
            frame.putpixel((x, y), (10, 10, 10))
    b = io.BytesIO(); frame.save(b, "PNG")

    async def call_model(_m):
        return "X60Y60"                                         # valid for the center crop

    res = gg.GroundedClick()
    out = _run(gg._zoom_refine(call_model, b.getvalue(), 130, 130, 20.0, 20.0,
                               "x", res, CFG, fsy=0))
    assert out.ok
    assert any("dark theme" in t for t in res.trace)


def test_zoom_out_of_range_reply_fails_loud():
    # A skip cell naming a coarse column outside the crop -> clean fail-loud, never a
    # wrong click (No Silent Defaults).
    res = gg.GroundedClick()

    async def call_model(_m):
        return "X90Y110"            # col_coarse 9 is outside the center crop's cols 1..3

    out = _run(gg._zoom_refine(call_model, _png(240, 260), 50, 130, 20.0, 20.0,
                               "x", res, CFG, fsy=0))
    assert not out.ok and out.pixel is None and "did not name a valid fine cell" in out.fail


# ── REQ-552: target rewriting + global-row labels under scroll ─────────

def test_rewrite_target_matrix_row_column():
    out = gg.rewrite_target("the Rarely checkbox in the DRA - Demo Reporting Application row")
    assert "row labeled 'DRA - Demo Reporting Application'" in out
    assert "column labeled 'Rarely'" in out
    out2 = gg.rewrite_target("Rarely for the DCA question")
    assert "row labeled 'DCA'" in out2 and "column labeled 'Rarely'" in out2
    out3 = gg.rewrite_target("the Often radio in the Sales row")
    assert "row labeled 'Sales'" in out3 and "column labeled 'Often'" in out3


def test_rewrite_target_passes_through_lone_targets():
    # A plain "<x> for <y>" with NO matrix anchor must NOT be hijacked.
    for t in ("the Submit button", "Navigate to the homepage", "the search field",
              "Submit for review", "Search for products", "the Submit button for review",
              "wait for the page to load", "Click DRA Rarely",        # anchorless -> passthrough
              "the Cancel option in the modal", "the OK option in the dialog"):
        assert gg.rewrite_target(t) == t


def test_zoom_uses_global_rows_with_scroll_offset():
    # REQ-552 invariant: skip-row labels are GLOBAL (offset by fsy). At fsy=200 the
    # located rows are 15..17, so X60Y150 grounds; the same label that would be valid at
    # fsy=0 (Y50 / row 5) is OUT of range -> fail loud. Proves fsy shifts the plane.
    res = gg.GroundedClick()

    async def cm_ok(_m):
        return "X60Y150"
    out = _run(gg._zoom_refine(cm_ok, _png(240, 260), 130, 130, 20.0, 20.0, "x", res, CFG, fsy=200))
    assert out.ok and out.pixel is not None

    res2 = gg.GroundedClick()

    async def cm_stale(_m):
        return "X60Y50"            # row 5 — only in range if fsy were 0
    out2 = _run(gg._zoom_refine(cm_stale, _png(240, 260), 130, 130, 20.0, 20.0, "x", res2, CFG, fsy=200))
    assert not out2.ok


def test_zoom_prompt_omits_gutter_text_for_lone_targets():
    # With no gutters attached (lone target / edge crop), the prompt must NOT
    # claim LEFT/TOP gutters exist — that would confuse the model and regress coarse grounding.
    from backend.generic_grounding import _zoom_messages
    txt = str(_zoom_messages(Image.new("RGB", (80, 80), "white"), "the Submit button",
                             has_gutters=False))
    assert "gutter" not in txt.lower()
    assert "X<n>" in txt and "X72Y113" in txt          # grid instructions still present


def test_zoom_keeps_long_row_label_gutter():
    # A verbose row label (wide bbox, LOW dark ratio) must NOT be dropped.
    frame = Image.new("RGB", (240, 260), "white")
    for x in range(5, 95):                                       # a long thin label line, left region
        frame.putpixel((x, 130), (0, 0, 0))
    b = io.BytesIO(); frame.save(b, "PNG")
    captured = {}

    async def call_model(msgs):
        captured["url"] = msgs[0]["content"][1]["image_url"]["url"]
        return "X60Y60"

    res = gg.GroundedClick()
    out = _run(gg._zoom_refine(call_model, b.getvalue(), 130, 130, 20.0, 20.0, "x", res, CFG, fsy=0))
    assert out.ok
    assert not any("DROPPING" in t for t in res.trace)          # label kept, not dropped
    import base64
    img = Image.open(io.BytesIO(base64.b64decode(captured["url"].split(",", 1)[1])))
    assert img.size[0] > 112                                     # gutter IS in the image (positive)


# ── REQ-555: ground_at_cell — grounding REFINES at the agent's located cell, no re-discovery ──
# The agent (REQ-554 mosaic) already correlated the target's row + column header across views
# and NAMED the global cell; ground_at_cell USES that and never re-navigates/re-derives the row
# (the step-9 bug where the grounder scrolled back to the headers and grounded the header cell).
# Geometry mirrors the harness: 240x260 png, 12 cols x 13 rows -> 20px cells (cell_w=cell_h=20).

def _ground_cell(h, col, grow, *, cw=20.0, ch=20.0, target="the Rarely checkbox in the BCSQLS row"):
    return _run(gg.ground_at_cell(h.capture, h.scroll, h.call_model, target, col, grow, cw, ch,
                                  cfg=CFG))


def test_parse_grid_cell_roundtrip_and_bounds():
    # the agent names a column-letter + GLOBAL row; no row_lo/row_hi window (it may name a row
    # not in the current frame). Validates col in [0,ccols) and row >= 1 only.
    assert gg.parse_grid_cell("H15", 12) == (7, 15)              # H=7, global row 15
    assert gg.parse_grid_cell("the cell is C11 i think", 12) == (2, 11)   # embedded in prose
    assert gg.parse_grid_cell("A1", 12) == (0, 1)
    assert gg.parse_grid_cell("hello", 12) is None              # junk
    assert gg.parse_grid_cell(None, 12) is None                 # no cell -> caller uses legacy path
    assert gg.parse_grid_cell("", 12) is None
    assert gg.parse_grid_cell("Z5", 12) is None                 # col 25 out of [0,12)
    assert gg.parse_grid_cell("H0", 12) is None                 # row must be >= 1
    # Multiple DISTINCT cell tokens are ambiguous -> None (caller re-asks), never
    # "first match wins". A single answer that happens to repeat collapses to one.
    assert gg.parse_grid_cell("see A1, click H15", 12) is None  # two distinct cells -> ambiguous
    assert gg.parse_grid_cell("H15 H15", 12) == (7, 15)         # same cell twice -> one
    assert gg.parse_grid_cell("A1 then ZZ9", 12) == (0, 1)      # ZZ9 out of range dropped -> one valid


def test_ground_at_cell_in_frame_zooms_without_navigating():
    # criteria 1-3: the agent's row is already in the live frame -> NO scroll, NO _ask_nav
    # re-discovery, just the Level-2 ZOOM for the pixel. cell (col2,row13): abs_y=(13-0.5)*20=250
    # < 260 = in the current view.
    # REQ-556: ground_at_cell now refines via the PARENT-ANCHORED grid (cell "C13" + fine sub),
    # so the reply is a refine cell "C13.<fcol><frow>", not a skip cell.
    h = _Harness([], zoom_reply="C13.11")
    res = _ground_cell(h, 2, 13)
    assert res.ok and res.pixel is not None
    assert h.scroll_calls == 0          # criterion 1: grounding did NOT re-navigate
    assert h.nav_calls == 0             # criterion 2: NO _ask_nav re-discovery
    assert h.zoom_calls == 1            # criterion 3: exactly one Level-2 refine call


def test_ground_at_cell_far_row_repositions_then_zooms():
    # criterion 4 (header far from row): the agent's row is well BELOW the current frame ->
    # reposition DOWN to the located row (reusing the agent's location — directional, never
    # _ask_nav), then zoom. cell (col2,row40): abs_y=(40-0.5)*20=790; frame 0..260.
    h = _Harness([], sy0=0, step_px=260, zoom_reply="C40.11")
    res = _ground_cell(h, 2, 40)
    assert res.ok and res.pixel is not None
    assert h.scroll_calls > 0           # brought the located row into view
    assert h.nav_calls == 0             # criterion 2: still NO navigation re-discovery
    assert all(d == "down" for d in h.directions)   # only moved toward the row, never yo-yo'd up


def test_ground_at_cell_missing_scrollY_fails_loud():
    # criterion 5 / No Silent Defaults: a GLOBAL row needs the frame's absolute scrollY to be
    # placed; a missing scrollY must fail loud (never guess), and never reach the zoom.
    h = _Harness([], sy_none=True, zoom_reply="X22Y42")
    res = _ground_cell(h, 2, 13)
    assert not res.ok and res.fail and "scrollY" in res.fail
    assert res.pixel is None
    assert h.zoom_calls == 0


def test_ground_at_cell_unreachable_row_fails_loud():
    # criterion 5: the located row cannot be brought into view (page won't scroll) -> fail loud,
    # no guessed pixel, no zoom.
    h = _Harness([], no_move=True, zoom_reply="X22Y42")
    res = _ground_cell(h, 2, 100)       # abs_y far below; scroll is a no-op
    assert not res.ok and res.fail
    assert res.pixel is None
    assert h.zoom_calls == 0


def test_ground_at_cell_column_out_of_frame_fails_loud():
    # The vx in-frame check (symmetric with the vy check) must fail loud when the
    # located column is OUTSIDE the viewport (a horizontally-scrolled layout this vertical-mosaic
    # path does not support) rather than zoom an empty edge region. col20*cw20 = abs_x=410 > vw=240;
    # row 1 keeps the row in-frame so the vx branch is the one that trips.
    h = _Harness([], zoom_reply="X22Y42")
    res = _ground_cell(h, 20, 1)
    assert not res.ok and res.fail and "column not in frame" in res.fail
    assert res.pixel is None
    assert h.zoom_calls == 0


# ── REQ-556: _refine_at_cell — parent-anchored refine, no column-header re-matching ──

def test_parse_refine_cell_roundtrip_and_bounds():
    # '<COL><ROW>.<fcol><frow>' -> {col 0-based, row 0-based coarse idx, fcol, frow}. crop spans
    # cols 6..8 (G,H,I), rows 6..8 (labels 7,8,9), fine=4.
    assert gg.parse_refine_cell("H8.21", 6, 3, 6, 3, 4) == {"col": 7, "row": 7, "fcol": 2, "frow": 1}
    assert gg.parse_refine_cell("i think H8.30", 6, 3, 6, 3, 4) == {"col": 7, "row": 7, "fcol": 3, "frow": 0}
    assert gg.parse_refine_cell("H8.99", 6, 3, 6, 3, 4) is None      # fine 9 out of [0,4)
    assert gg.parse_refine_cell("Z9.11", 6, 3, 6, 3, 4) is None      # coarse out of crop span
    assert gg.parse_refine_cell("NONE", 6, 3, 6, 3, 4) is None
    assert gg.parse_refine_cell("", 6, 3, 6, 3, 4) is None
    # A 3rd fine digit must FAIL the parse (no silent truncation to a wrong sub-cell).
    assert gg.parse_refine_cell("H8.213", 6, 3, 6, 3, 4) is None
    # Multiple DISTINCT valid cells are ambiguous -> None (matches parse_grid_cell policy);
    # the same cell repeated collapses to one.
    assert gg.parse_refine_cell("between H8.21 and H8.22", 6, 3, 6, 3, 4) is None
    assert gg.parse_refine_cell("H8.21 H8.21", 6, 3, 6, 3, 4) == {"col": 7, "row": 7, "fcol": 2, "frow": 1}


def test_refine_at_cell_attaches_in_frame_row_gutter():
    # REQ-556 criterion 5: a dark row-label in the left margin is carried as the LEFT
    # gutter (not dropped), and the click pixel still maps into the CROP (the gutter is display-only,
    # never shifts the coordinate).
    from PIL import Image as _I, ImageDraw as _D
    im = _I.new("RGB", (260, 260), "white")
    _D.Draw(im).rectangle([10, 100, 60, 160], fill=(20, 20, 20))   # a dark "row label" left of the crop
    buf = io.BytesIO(); im.save(buf, "PNG")

    async def model(msgs):
        return "K7.21"                                              # col idx 10 = 'K', row 7
    res = gg.GroundedClick()
    out = _run(gg._refine_at_cell(model, buf.getvalue(), 200, 130, 20.0, 20.0, 10, 7, "x", res, CFG, fsy=0))
    assert out.ok and out.pixel is not None
    assert not any("left-gutter" in t for t in res.trace)          # gutter attached, NOT dropped
    px, _py = out.pixel
    assert 175 <= px <= 225                                        # pixel in the crop span (cx0..cx1)


def _refine(model, frame, vx, vy, col, grow, target="the Rarely checkbox in BCSQLS row", fsy=0):
    res = gg.GroundedClick()
    out = _run(gg._refine_at_cell(model, frame, vx, vy, 20.0, 20.0, col, grow, target, res, CFG, fsy=fsy))
    return out, res


def test_refine_at_cell_parent_anchored_no_header_rematch():
    # the refine prompt names the PARENT cell (G7), tells the model NOT to re-identify the
    # column/row, and does NOT instruct matching a column header in a TOP gutter (criterion 3).
    seen = {}

    async def model(msgs):
        seen["text"] = msgs[0]["content"][0]["text"]
        return "G7.21"
    out, res = _refine(model, _png(240, 260), 130, 130, 6, 7)
    assert out.ok and out.pixel is not None
    assert "G7" in seen["text"]                          # parent identity visible/stated
    assert "do NOT need to re-identify" in seen["text"]  # refine, not re-find
    assert "TOP gutter" not in seen["text"]              # no column-header dependence


def test_refine_at_cell_none_fails_not_crashes():
    async def model(msgs):
        return "NONE"
    out, res = _refine(model, _png(240, 260), 130, 130, 6, 7)
    assert not out.ok and out.fail and "refine" in out.fail
    assert out.pixel is None


def test_ground_at_cell_prompt_carries_parent_label_from_col_grow():
    # Integration: ground_at_cell -> _refine_at_cell must emit the parent label derived
    # from (col, grow). A col/grow swap at the call site would surface here as a wrong label.
    seen = {}

    async def capture():
        return _png(240, 260), 0
    async def scroll(_d):
        return ScrollOutcome(method="window", dx=0, dy=0, scroll_y=0)
    async def call_model(msgs):
        if _is_zoom(msgs):
            seen["text"] = msgs[0]["content"][0]["text"]
            return "C13.11"
        return "{}"
    res = _run(gg.ground_at_cell(capture, scroll, call_model, "the target", 2, 13, 20.0, 20.0, cfg=CFG))
    assert res.ok and res.pixel is not None
    assert "C13" in seen.get("text", "")          # col idx 2 -> 'C', grow 13 -> parent 'C13'
    assert "M2" not in seen.get("text", "")        # a (col,grow)->(grow,col) swap would say 'M2'
