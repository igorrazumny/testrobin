"""REQ-542 tests for the agent_orchestrator grid-grounding wiring.

Covers the pure branch-decision helper + the safety invariants (flag default
off so the legacy path stays pristine; verification_method registered). The
full async click-path is exercised by the live validation gate.
"""
from __future__ import annotations

from backend import agent_orchestrator as ao
from backend.grid_grounding import GroundResult


def test_req551_act_tools_exclude_done():
    # ACT phase: the model can act but NOT end the step (no `done`). `skip` lets it
    # decline to act when the target is already in the desired state (REQ-551).
    names = {t["function"]["name"] for t in ao.ACT_TOOLS}
    assert "done" not in names
    # ACT_TOOLS is an explicit ALLOW-LIST (not all-but-done), so verdict tools can
    # never leak into ACT even if a future tool is appended to TOOLS. Lock the exact set.
    assert names == ao._ACT_TOOL_NAMES | {"skip"}
    assert names.isdisjoint({"done_pass", "done_fail", "retry", "done"})
    # skip is NON-mutating, but NOT retryable: it leaves the screen unchanged,
    # so a skip<->retry disagreement would deadlock — an unconfirmed skip just fails.
    assert "skip" not in ao._MUTATING_TOOLS and "skip" not in ao._RETRYABLE_TOOLS


def test_req551_verify_tools_are_verdict_only():
    # VERIFY phase: verdict tools ONLY — NO action tools, so the model physically
    # cannot re-click and toggle off its own correct action (the structural fix).
    names = {t["function"]["name"] for t in ao.VERIFY_TOOLS}
    assert names == {"done_pass", "done_fail", "retry"}
    assert names.isdisjoint({"click", "type_text", "scroll", "wait", "navigate"})


def test_req551_mutating_tools_never_retry():
    # A `retry` verdict force-fails a mutating action (no destructive re-click);
    # only scroll/wait may loop back to ACT.
    assert ao._MUTATING_TOOLS == frozenset({"click", "type_text", "navigate"})
    assert "scroll" not in ao._MUTATING_TOOLS and "wait" not in ao._MUTATING_TOOLS


def test_req551_verify_outcome_retry_policy():
    # the core safety state machine, as a pure function.
    assert ao._verify_outcome("done_pass", "click") == "pass"
    assert ao._verify_outcome("done_fail", "click") == "fail"
    # retry verdict on a MUTATING action -> NEVER retry (would toggle/double-submit) -> fail
    for m in ("click", "type_text", "navigate"):
        assert ao._verify_outcome("retry", m) == "fail"
    # retry verdict on a non-destructive scroll/wait -> loop back to ACT
    assert ao._verify_outcome("retry", "scroll") == "retry"
    assert ao._verify_outcome("retry", "wait") == "retry"
    # a FAILED verify (verdict "" because the call/capture errored) is NOT a
    # free re-act — a mutating action force-fails; only scroll/wait may retry.
    assert ao._verify_outcome("", "click") == "fail"
    assert ao._verify_outcome("", "scroll") == "retry"
    assert ao._verify_outcome("garbage", "type_text") == "fail"
    # Skip is NOT retryable (would deadlock on the unchanged screen) -> a skip
    # VERIFY won't confirm just fails.
    assert ao._verify_outcome("retry", "skip") == "fail"


def test_req551_execute_tool_skip_is_noop():
    # The skip ACT tool is a pure no-op that returns "done" (then VERIFY judges
    # the unchanged end-state). Locks that skip never dispatches a browser action.
    import asyncio
    out = asyncio.new_event_loop().run_until_complete(
        ao._execute_tool("skip", {"reason": "already checked"}, None, None, None, 1))
    assert out == "done"


def test_req551_prompts_format_cleanly():
    a = ao.ACT_PROMPT.format(step_text="Click the Rarely checkbox")
    assert "Click the Rarely checkbox" in a and "ONE action" in a
    v = ao.VERIFY_PROMPT.format(step_text="Click the Rarely checkbox", action="click")
    assert "Click the Rarely checkbox" in v and "done_pass" in v and "END-STATE" in v


def test_flag_defaults_off_legacy_path_pristine():
    # With the flag off, click keeps the legacy REQ-052 path (prod unchanged).
    assert ao.GRID_GROUNDING_ENABLED is False


def test_grid_unverified_in_verification_methods_enum():
    # REQ-036 closed enumeration must include the new failure method.
    assert "grid_unverified" in ao.VERIFICATION_METHODS


def test_locate_click_target_wired():
    assert hasattr(ao, "locate_click_target")


def test_use_grid_grounding_routing(monkeypatch):
    # Flag OFF (default): never routes to grid.
    monkeypatch.setattr(ao, "GRID_GROUNDING_ENABLED", False)
    assert ao._use_grid_grounding("click") is False
    assert ao._use_grid_grounding("type_text") is False
    # Flag ON: grid for click ONLY; type_text stays on the legacy path (#2 regression guard).
    monkeypatch.setattr(ao, "GRID_GROUNDING_ENABLED", True)
    assert ao._use_grid_grounding("click") is True
    assert ao._use_grid_grounding("type_text") is False
    assert ao._use_grid_grounding("scroll") is False


def test_grid_click_feedback_is_confident():
    # REQ-544: the click-result message must counter the agent's telemetry-
    # observed doubts ("missed" / "stale") and cue done(pass) on a vanished target.
    msg = ao._grid_click_feedback(598, 474)
    assert "(598,474)" in msg
    assert "done(result=pass)" in msg
    assert "fresh" in msg.lower() and "stale" in msg.lower()
    # softened: no "did not miss" overclaim; preserves a retry path for a genuine miss
    assert "retry" in msg.lower()
    # REQ-544 Phase 2: a marker in the frame is a post-action indicator, NOT staleness
    # (the persisting-reticle misread is what made the agent wander after the modal click).
    assert "marker" in msg.lower()


def test_generic_grid_path_sends_no_live_marker():
    # REQ-544 Phase 2: the generic/grid click branch must NOT send a live
    # show_marker (evidence-only — a persisting reticle made the agent misread its fresh
    # frame as stale and wander after a successful click). Source-level lock: the inline
    # branch in agent_execute_run isn't async-harnessed, so assert the live-marker call is
    # absent from that branch (and the EVIDENCE-ONLY rationale is present).
    import inspect
    src = inspect.getsource(ao.agent_execute_run)
    start = src.index("if used_generic:")
    end = src.index("and not used_generic")        # start of the dormant REQ-542 grid path
    generic_branch = src[start:end]
    assert "_build_show_marker_msg" not in generic_branch
    assert "EVIDENCE-ONLY" in generic_branch
    assert "_overlay_target_dot" in generic_branch  # evidence overlay IS kept


def test_record_click_result():
    # REQ-544: confident feedback only on a grid click that DISPATCHED (allow-list);
    # failures/timeouts and non-grid clicks keep the raw result.
    fb = ao._grid_click_feedback(5, 6)
    assert ao._record_click_result(True, (5, 6), "done") == fb
    assert ao._record_click_result(True, (5, 6), "failed") == "failed"
    assert ao._record_click_result(True, (5, 6), "timeout") == "timeout"
    assert ao._record_click_result(True, (5, 6), "weird_new_state") == "weird_new_state"  # allow-list
    assert ao._record_click_result(False, None, "done") == "done"
    assert ao._record_click_result(True, None, "done") == "done"


def test_build_hide_marker_msg():
    # REQ-542 marker teardown payload (used in the finally block to guarantee
    # the visibility marker is hidden even on timeout).
    assert ao._build_hide_marker_msg(4) == {"type": "hide_marker", "step": 4}
    assert ao._build_hide_marker_msg(4, "gen-9") == {
        "type": "hide_marker", "step": 4, "generationId": "gen-9"}


def test_grid_decision_click_on_success():
    assert ao._grid_decision(GroundResult(pixel=(100, 200))) == "click"


def test_grid_decision_scroll_on_not_visible():
    assert ao._grid_decision(GroundResult(abstain="NOT_VISIBLE")) == "scroll"


def test_grid_decision_fail_on_failure_or_none():
    assert ao._grid_decision(GroundResult(fail="circuit breaker")) == "fail"
    assert ao._grid_decision(None) == "fail"


def test_grid_decision_fail_when_pixel_but_also_failed():
    # provisional-pixel-leak guard: a pixel set alongside fail is NOT a click.
    assert ao._grid_decision(GroundResult(pixel=(1, 2), fail="exhausted")) == "fail"


def test_req553_nav_tools_skip_verify_set():
    # REQ-553: scroll/wait are pure navigation — they skip VERIFY and re-ACT. They must NOT
    # be mutating (a mutating action is terminal), and the loop budget gives scroll headroom.
    assert ao._NAV_TOOLS == frozenset({"scroll", "wait"})
    assert ao._NAV_TOOLS.isdisjoint(ao._MUTATING_TOOLS)
    assert ao._STEP_MAX_CYCLES >= 5            # room to scroll to off-screen rows


def test_req553_loop_skips_verify_on_navigation():
    # Lock the control flow: the per-step loop must `continue` (skip VERIFY) on a nav tool
    # BEFORE the VERIFY phase, and use the nav budget for the loop bound.
    import inspect
    src = inspect.getsource(ao.agent_execute_run)
    assert "for attempt in range(_STEP_MAX_CYCLES)" in src
    exec_tool = src.index("tool_result = await _execute_tool(")
    nav_skip = src.index("if tool_name in _NAV_TOOLS:")
    verify_phase = src.index("REQ-551 VERIFY phase")
    # order: execute the tool -> THEN the nav-skip continue -> THEN (mutating only) VERIFY.
    # So a nav tool IS executed (the scroll happens) but is NOT verified.
    assert exec_tool < nav_skip < verify_phase
    assert "continue" in src[nav_skip:verify_phase]


def test_req554_act_prompt_describes_mosaic_accumulation():
    # REQ-554: the ACT prompt must tell the model it sees a MOSAIC of accumulated screenshots
    # on one shared grid (kept across scrolls), not a single screenshot.
    p = ao.ACT_PROMPT
    assert "MOSAIC" in p and "KEEP" in p
    assert "CONTINUE ACROSS" in p.upper() and "scroll position" in p
    assert "previous screenshots are KEPT" in p


def test_req554_grid_act_tile_continuous_both_axes():
    # REQ-554: tiles at different scroll positions share ONE coordinate space — a tile lower
    # on the page gets HIGHER row labels and a tile further right gets later column labels
    # (continuity in both axes), so the model can correlate across tiles.
    import base64 as _b64, io as _io
    from PIL import Image
    from backend.generic_grounding import _grid_tile, DEFAULTS as G
    buf = _io.BytesIO(); Image.new("RGB", (240, 260), "white").save(buf, "PNG")
    raw = buf.getvalue(); cell_h = 260 / G["coarse_rows"]
    _, top0, _ = _grid_tile(raw, G["coarse_cols"], G["coarse_rows"], cell_h, 0,
                            G["no_resize_long_edge"], G["no_resize_megapixels"])
    _, topN, _ = _grid_tile(raw, G["coarse_cols"], G["coarse_rows"], cell_h, 2000,
                            G["no_resize_long_edge"], G["no_resize_megapixels"])
    assert top0 == 1 and topN > top0            # lower tile -> higher (continuous) row labels
    # X-axis continuity — a tile scrolled RIGHT renders a DIFFERENT grid (later column
    # labels) than the same tile at x=0. _grid_tile only returns row labels, so compare the
    # gridded pixels: x=0 vs x=2000 must differ.
    from PIL import ImageChops
    gx0, _, _ = _grid_tile(raw, G["coarse_cols"], G["coarse_rows"], cell_h, 0,
                           G["no_resize_long_edge"], G["no_resize_megapixels"], scroll_x=0)
    gxN, _, _ = _grid_tile(raw, G["coarse_cols"], G["coarse_rows"], cell_h, 0,
                           G["no_resize_long_edge"], G["no_resize_megapixels"], scroll_x=2000)
    assert ImageChops.difference(gx0, gxN).getbbox() is not None
    # the helper takes an _ActTile + a shared reference height and returns a valid gridded PNG
    tile = ao._ActTile(_b64.b64encode(raw).decode(), 0, 2000, 240, 260)
    out = ao._grid_act_tile(tile, 260, 240)
    assert out and out != tile.b64
    Image.open(_io.BytesIO(_b64.b64decode(out)))   # decodes as an image


def test_req554_grid_labels_continuous_across_adjacent_tiles():
    # Behavioral: row labels CONTINUE across tiles — a tile scrolled down exactly
    # one viewport picks up where the previous tile's labels ended. With cell_h=20, vh=260,
    # crows=13: tile@0 spans rows 1..13; tile@260 starts at row 14 (= prev bottom 13 + 1).
    from backend.generic_grounding import _grid_tile, DEFAULTS as G
    import io as _io
    from PIL import Image
    buf = _io.BytesIO(); Image.new("RGB", (240, 260), "white").save(buf, "PNG")
    raw = buf.getvalue(); cell_h = 260 / G["coarse_rows"]      # 20.0
    _, top0, bot0 = _grid_tile(raw, G["coarse_cols"], G["coarse_rows"], cell_h, 0,
                               G["no_resize_long_edge"], G["no_resize_megapixels"])
    _, top1, _ = _grid_tile(raw, G["coarse_cols"], G["coarse_rows"], cell_h, 260,
                            G["no_resize_long_edge"], G["no_resize_megapixels"])
    assert top0 == 1 and bot0 == 13
    assert top1 == bot0 + 1                       # row 14 immediately follows row 13 — continuous


def test_req554_grid_act_tile_uses_shared_reference_height_not_own():
    # The helper anchors cell_h to the SHARED ref height, NOT each tile's own img_h —
    # so two tiles with the same pixels + scroll but DIFFERENT declared img_h render IDENTICALLY
    # when gridded against the same reference (label continuity preserved across a viewport change).
    import base64 as _b64, io as _io
    from PIL import Image, ImageChops
    buf = _io.BytesIO(); Image.new("RGB", (240, 260), "white").save(buf, "PNG")
    raw = _b64.b64encode(buf.getvalue()).decode()
    a = ao._grid_act_tile(ao._ActTile(raw, 0, 100, 240, 260), 260, 240)
    b = ao._grid_act_tile(ao._ActTile(raw, 0, 100, 240, 999), 260, 240)   # own img_h differs; ref is shared
    assert ImageChops.difference(
        Image.open(_io.BytesIO(_b64.b64decode(a))).convert("RGB"),
        Image.open(_io.BytesIO(_b64.b64decode(b))).convert("RGB")).getbbox() is None


def test_req554_render_grid_x_offset_shifts_columns_byte_identical_default():
    # REQ-554: x_offset_px=0.0 (default) is byte-identical to the prior column grid; a
    # positive x_offset shifts the column labels (columns continue across horizontal moves).
    import io as _io
    from PIL import Image, ImageChops
    from backend import grid_render as gr
    im = Image.new("RGB", (240, 260), (250, 250, 250))
    a, _, _ = gr.render_grid(im, 12, 13, (0, 90, 255), (255, 255, 255))
    b, _, _ = gr.render_grid(im, 12, 13, (0, 90, 255), (255, 255, 255), x_offset_px=0.0)
    assert ImageChops.difference(a, b).getbbox() is None            # default unchanged
    c, _, _ = gr.render_grid(im, 12, 13, (0, 90, 255), (255, 255, 255), col_start=3, x_offset_px=7.0)
    assert ImageChops.difference(a, c).getbbox() is not None        # offset changes the grid


def test_req554_act_user_content_holds_all_gathered_views():
    # REQ-554 behavioral testable: after N moves, the payload built for the next turn contains
    # ALL N gathered views (one image part each), not just the latest.
    import base64 as _b64, io as _io
    from PIL import Image
    buf = _io.BytesIO(); Image.new("RGB", (240, 260), "white").save(buf, "PNG")
    raw = _b64.b64encode(buf.getvalue()).decode()
    tiles = {                                                       # 3 distinct (y,x) views
        (0, 0):    ao._ActTile(raw, 0, 0, 240, 260),
        (500, 0):  ao._ActTile(raw, 0, 500, 240, 260),
        (1000, 0): ao._ActTile(raw, 0, 1000, 240, 260),
    }
    content = ao._act_user_content(tiles, "click the Rarely checkbox in the BCSQLS row", (260, 240))
    images = [c for c in content if c.get("type") == "image_url"]
    assert len(images) == 3                                         # ALL gathered views present
    assert content[0]["type"] == "text" and "3 screenshot" in content[0]["text"]


def _cap(sy=0, sx=0):
    return {"viewport": {"scrollY": sy, "scrollX": sx}} if sy is not None else {"viewport": {}}


def test_req554_accumulate_fails_loud_on_missing_scrolly():
    # criterion 6 (behavioral): a capture with no scrollY raises (fail loud), never a silent 0.
    import pytest
    with pytest.raises(ValueError):
        ao._accumulate_act_tile({}, None, _cap(sy=None), "b64", 240, 260, 2)


def test_req554_accumulate_collapses_near_dups_and_keeps_anchor():
    # criterion 4 + 3 (behavioral): two captures within the epsilon collapse to ONE; the anchor
    # dims stay the CHRONOLOGICALLY-FIRST view even after scrolling UP (smaller scroll_y).
    tiles = {}
    anchor = ao._accumulate_act_tile(tiles, None, _cap(sy=1000), "first", 240, 260, 2)
    assert anchor == (260, 240) and len(tiles) == 1
    # scroll UP to the page top (different size view) — anchor must NOT change to this view
    anchor = ao._accumulate_act_tile(tiles, anchor, _cap(sy=0), "top", 999, 888, 2)
    assert anchor == (260, 240) and len(tiles) == 2          # anchor preserved; both kept
    # a near-duplicate of the first (within 2px) collapses it, not adds a 3rd
    anchor = ao._accumulate_act_tile(tiles, anchor, _cap(sy=1001), "first-again", 240, 260, 2)
    assert anchor == (260, 240) and len(tiles) == 2


def test_req554_act_user_content_orders_top_to_bottom():
    # criterion 2 (behavioral): the payload presents views ordered top→bottom (by scroll_y).
    import base64 as _b64, io as _io
    from PIL import Image
    buf = _io.BytesIO(); Image.new("RGB", (240, 260), "white").save(buf, "PNG")
    raw = _b64.b64encode(buf.getvalue()).decode()
    tiles = {(1000, 0): ao._ActTile(raw, 0, 1000, 240, 260),
             (0, 0): ao._ActTile(raw, 0, 0, 240, 260)}        # inserted out of order
    content = ao._act_user_content(tiles, "x", (260, 240))
    texts = [c["text"] for c in content if c.get("type") == "text" and "scroll position" in c["text"]]
    assert texts[0].endswith("Y=0:") and texts[1].endswith("Y=1000:")   # top first


def test_req554_loop_wires_helper_and_resets():
    # the loop resets per step, calls the extracted accumulator, and builds from ALL views.
    import inspect
    src = inspect.getsource(ao.agent_execute_run)
    assert "act_tiles: dict[tuple[int, int], _ActTile] = {}" in src     # reset per step
    assert "act_anchor: tuple | None = None" in src                     # chronological anchor reset
    assert "_accumulate_act_tile(" in src                               # extracted accumulator
    assert "_act_user_content(act_tiles, safe_step, act_anchor)" in src # send ALL views + anchor
    assert 'f"data:image/png;base64,{screenshot_b64}"' not in src       # no single-screenshot build


def test_req554_scroll_x_from_capture_zero_missing_loud_garbage():
    # No Silent Defaults: a genuinely-absent scrollX -> 0 (no horizontal scroll);
    # a PRESENT but unparseable scrollX -> fail loud (never a silent 0 that misaligns columns).
    import pytest
    from backend.generic_grounding import scroll_x_from_capture as sx
    assert sx({"viewport": {"scrollX": 640}}) == 640
    assert sx({"viewport": {}}) == 0 and sx(None) == 0 and sx({}) == 0
    with pytest.raises(ValueError):
        sx({"viewport": {"scrollX": "garbage"}})


def test_req554_grid_act_tile_uses_shared_reference_width_not_own():
    # Criterion 3, X-axis symmetric: the helper anchors cell_w to the SHARED ref width,
    # NOT each tile's own — so two tiles with the same pixels + horizontal scroll but DIFFERENT
    # declared img_w render IDENTICALLY against the same reference (column continuity under a
    # viewport WIDTH change).
    import base64 as _b64, io as _io
    from PIL import Image, ImageChops
    buf = _io.BytesIO(); Image.new("RGB", (240, 260), "white").save(buf, "PNG")
    raw = _b64.b64encode(buf.getvalue()).decode()
    a = ao._grid_act_tile(ao._ActTile(raw, 100, 0, 240, 260), 260, 240)
    b = ao._grid_act_tile(ao._ActTile(raw, 100, 0, 999, 260), 260, 240)   # own img_w differs; ref shared
    assert ImageChops.difference(
        Image.open(_io.BytesIO(_b64.b64decode(a))).convert("RGB"),
        Image.open(_io.BytesIO(_b64.b64decode(b))).convert("RGB")).getbbox() is None


# ── REQ-555: orchestrator routing — ground AT the agent-located cell vs legacy path ──
# Covers the wiring branch (`_g555 = _req555_locate(...)`) that the unit tests for
# ground_at_cell in test_generic_grounding.py cannot reach: parse the tool arg, require a
# mosaic anchor, and map the cell to the shared-grid (col, grow, cell_w, cell_h).

def test_req555_locate_routes_named_cell_to_ground_at_cell():
    # anchor view 240w x 260h, 12 cols x 13 rows -> cell_w=20, cell_h=20. cell "H15": H=7.
    anchor = (260, 240)                                   # (img_h, img_w) — chronological 1st view
    out = ao._req555_locate({"cell": "H15", "description": "Rarely in BCSQLS"}, anchor)
    assert out is not None
    col, grow, cw, ch = out
    assert (col, grow) == (7, 15)
    assert cw == 240 / ao.GG_DEFAULTS["coarse_cols"]      # shared anchor grid scale
    assert ch == 260 / ao.GG_DEFAULTS["coarse_rows"]


def test_req555_locate_no_cell_uses_legacy_path():
    # criterion 6: a click WITHOUT a named cell -> None -> caller runs legacy ground_target.
    assert ao._req555_locate({"description": "Submit"}, (260, 240)) is None


def test_req555_locate_unusable_cell_or_no_anchor_returns_none():
    # an unparseable / out-of-range cell, or no mosaic anchor yet, -> None (caller logs loudly
    # and falls back — never silently routes a malformed cell into ground_at_cell).
    assert ao._req555_locate({"cell": "garbage"}, (260, 240)) is None
    assert ao._req555_locate({"cell": "ZZ9"}, (260, 240)) is None      # col out of [0,12)
    assert ao._req555_locate({"cell": "H15"}, None) is None            # no anchor
    assert ao._req555_locate({}, (260, 240)) is None


# ── REQ-555: bounded re-ask on an unusable cell (2026-06-06 — re-ask then fail loud) ──
# When the agent names a matrix cell that doesn't parse, the orchestrator re-asks the ACT model
# ONCE for a valid cell (never falls back to ground_target's re-exploration) and fails loud if
# the re-ask still yields nothing usable.

import asyncio as _asyncio


def _provider_reply(arguments: str):
    class _R:
        status_code = 200
        def raise_for_status(self):
            pass
        def json(self):
            return {"choices": [{"message": {"tool_calls": [
                {"function": {"name": "click", "arguments": arguments}}]}}]}
    return _R()


def test_req555_reask_maps_corrected_cell(monkeypatch):
    # the re-ask model returns a corrected click(cell="H15") -> mapped to the located tuple.
    monkeypatch.setattr(ao, "_provider_call_chat",
                        lambda *a, **k: _provider_reply('{"cell":"H15","description":"x"}'))
    out = _asyncio.new_event_loop().run_until_complete(
        ao._reask_act_cell([{"role": "user", "content": "x"}], ao.ACT_TOOLS,
                           "garbage", (260, 240), "step 9"))
    assert out == (7, 15, 240 / ao.GG_DEFAULTS["coarse_cols"], 260 / ao.GG_DEFAULTS["coarse_rows"])


def test_req555_reask_still_bad_returns_none(monkeypatch):
    # re-ask STILL returns an unusable cell -> None -> caller fails loud (no ground_target fallback).
    monkeypatch.setattr(ao, "_provider_call_chat",
                        lambda *a, **k: _provider_reply('{"cell":"nope","description":"x"}'))
    out = _asyncio.new_event_loop().run_until_complete(
        ao._reask_act_cell([{"role": "user", "content": "x"}], ao.ACT_TOOLS,
                           "garbage", (260, 240), "step 9"))
    assert out is None


def test_req555_reask_no_tool_call_returns_none(monkeypatch):
    # re-ask returns no tool call (model emitted prose) -> None -> fail loud.
    class _R:
        status_code = 200
        def raise_for_status(self):
            pass
        def json(self):
            return {"choices": [{"message": {"content": "I am not sure", "tool_calls": []}}]}
    monkeypatch.setattr(ao, "_provider_call_chat", lambda *a, **k: _R())
    out = _asyncio.new_event_loop().run_until_complete(
        ao._reask_act_cell([{"role": "user", "content": "x"}], ao.ACT_TOOLS,
                           "garbage", (260, 240), "step 9"))
    assert out is None


def test_req555_reask_non_click_tool_returns_none(monkeypatch):
    # A re-ask that returns a non-click tool (e.g. scroll) carries no cell -> None.
    def _scroll_reply(*a, **k):
        class _R:
            status_code = 200
            def raise_for_status(self):
                pass
            def json(self):
                return {"choices": [{"message": {"tool_calls": [
                    {"function": {"name": "scroll", "arguments": '{"direction":"down"}'}}]}}]}
        return _R()
    monkeypatch.setattr(ao, "_provider_call_chat", _scroll_reply)
    out = _asyncio.new_event_loop().run_until_complete(
        ao._reask_act_cell([{"role": "user", "content": "x"}], ao.ACT_TOOLS,
                           "garbage", (260, 240), "step 9"))
    assert out is None


def test_req555_reask_drops_assistant_turns_for_openai_safety(monkeypatch):
    # The re-ask must not forward an assistant tool_calls turn (orphan -> HTTP 400).
    seen = {}

    def _capture(*a, **k):
        seen["messages"] = a[1] if len(a) > 1 else k.get("messages")
        class _R:
            status_code = 200
            def raise_for_status(self):
                pass
            def json(self):
                return {"choices": [{"message": {"tool_calls": [
                    {"function": {"name": "click", "arguments": '{"cell":"H15"}'}}]}}]}
        return _R()
    monkeypatch.setattr(ao, "_provider_call_chat", _capture)
    msgs = [{"role": "system", "content": "s"},
            {"role": "user", "content": "u"},
            {"role": "assistant", "content": None,
             "tool_calls": [{"function": {"name": "click", "arguments": "{}"}}]}]
    _asyncio.new_event_loop().run_until_complete(
        ao._reask_act_cell(msgs, ao.ACT_TOOLS, "garbage", (260, 240), "step 9"))
    roles = [m["role"] for m in seen["messages"]]
    assert "assistant" not in roles            # orphan tool_calls turn dropped
    assert roles[-1] == "user"                 # ends on the clarification (no HTTP 400)
