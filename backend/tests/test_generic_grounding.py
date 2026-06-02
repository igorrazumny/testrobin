"""REQ-545 Phase 1 tests — the mosaic capture engine.

Drives the async engine with fake capture/scroll/call_model callbacks (no
event loop infra needed beyond asyncio.run), covering: single-viewport (page
fits), document-scroll tiling with exact overlap cropping, the geometry-first /
AI-second edge logic, inner-container (window-static) scrolling, fail-loud
scroll caps, fail-loud payload budget, and edge-answer parsing.
"""
from __future__ import annotations

import asyncio
import io

import pytest
from PIL import Image

from backend import generic_grounding as gg
from backend.generic_grounding import ScrollOutcome


def _png(w: int = 800, h: int = 1000, color=(255, 255, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _img_size(png: bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(png)).size


def _fakes(shots: list[bytes], scrolls: list[ScrollOutcome], answers: list[str]):
    """Build async capture/scroll/call_model that pop from the given queues."""
    sh, sc, an = list(shots), list(scrolls), list(answers)

    async def capture():
        return sh.pop(0)

    async def scroll(direction):
        return sc.pop(0)

    async def call_model(messages):
        return an.pop(0)

    return capture, scroll, call_model


# ── parse_edge_answer ────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,expect", [
    ('{"reached_end": true}', True),
    ('{"reached_end": false}', False),
    ("reached_end=false", False),
    ("yes", True), ("no", False),
    # chatty/ambiguous prose now returns None (fail loud), no phrase guess
    ("It reached the end of the page.", None),
    ("The page scrolled and revealed new content.", None),
    ("", None), ("banana", None),
])
def test_parse_edge_answer(text, expect):
    assert gg.parse_edge_answer(text) == expect


# ── single viewport (page fits) ──────────────────────────────────────────────

def test_single_viewport_one_tile():
    # First scroll attempt: window static -> ask model -> reached_end => stop.
    cap, scr, cm = _fakes(
        shots=[_png(), _png()],
        scrolls=[ScrollOutcome(method="wheel_dispatched")],
        answers=['{"reached_end": true}'],
    )
    tiles, fail, trace = asyncio.run(gg.capture_strip(cap, scr, cm, "y"))
    assert fail is None
    assert len(tiles) == 1
    assert tiles[0].page_y == 0 and _img_size(tiles[0].png) == (800, 1000)


# ── document scroll: exact overlap cropping ──────────────────────────────────

def test_document_scroll_tiles_and_overlap():
    cap, scr, cm = _fakes(
        shots=[_png(), _png(), _png(), _png()],
        scrolls=[ScrollOutcome("wheel", dy=600),
                 ScrollOutcome("wheel", dy=600),
                 ScrollOutcome("wheel_dispatched")],
        answers=['{"reached_end": true}'],   # only consulted on the static scroll
    )
    tiles, fail, trace = asyncio.run(gg.capture_strip(cap, scr, cm, "y"))
    assert fail is None
    assert len(tiles) == 3
    # fresh strips start at the PREVIOUS viewport bottom (cum+viewport),
    # not the scroll offset — tile1 top=0+1000=1000, tile2 top=600+1000=1600.
    assert [t.page_y for t in tiles] == [0, 1000, 1600]
    # tile0 = full viewport (1000); strips = delta = 600 (1000 - overlap(1000,600)=400)
    assert [_img_size(t.png)[1] for t in tiles] == [1000, 600, 600]
    assert [_img_size(t.png)[0] for t in tiles] == [800, 800, 800]


def test_no_model_call_when_window_moves():
    # Every scroll moves the window (exact geometry) then ends; the edge model
    # is consulted ONCE, only on the final window-static scroll.
    calls = {"n": 0}

    async def cap():
        return _png()

    outs = [ScrollOutcome("wheel", dy=600), ScrollOutcome("wheel_dispatched")]

    async def scr(direction):
        return outs.pop(0)

    async def cm(messages):
        calls["n"] += 1
        return '{"reached_end": true}'

    tiles, fail, trace = asyncio.run(gg.capture_strip(cap, scr, cm, "y"))
    assert fail is None and len(tiles) == 2
    assert calls["n"] == 1  # geometry-first: no model call for the moving scroll


# ── inner container (window static, but content scrolled) ────────────────────

def test_inner_container_scroll_fails_loud():
    # REQ-548 #3: window static (scroll_y!=0) but the model says content scrolled
    # = inner-container/native scroll whose delta we CANNOT measure. We must FAIL
    # LOUD (not fake delta=nominal and build a corrupted mosaic).
    cap, scr, cm = _fakes(
        shots=[_png(), _png()],
        scrolls=[ScrollOutcome("wheel_dispatched", scroll_y=300)],  # static, not at top
        answers=['{"reached_end": false}'],                          # content scrolled
    )
    tiles, fail, trace = asyncio.run(gg.capture_strip(cap, scr, cm, "y"))
    assert fail is not None and "inner-container" in fail


def test_single_viewport_short_circuits_no_model_call():
    # REQ-548 #6: first scroll window-static at scroll_y==0 -> page fits -> single
    # tile, NO AI edge-check (model must not be called).
    called = {"n": 0}

    async def cap():
        return _png()

    async def scr(direction):
        return ScrollOutcome("wheel_dispatched", scroll_y=0)  # at top, static

    async def cm(messages):
        called["n"] += 1
        return '{"reached_end": true}'

    tiles, fail, trace = asyncio.run(gg.capture_strip(cap, scr, cm, "y"))
    assert fail is None and len(tiles) == 1 and called["n"] == 0  # short-circuit, no model call


# ── fail-loud caps ───────────────────────────────────────────────────────────

def test_scroll_cap_fails_loud():
    # Window keeps moving forever -> never ends -> cap hit -> loud fail.
    async def cap():
        return _png()

    async def scr(direction):
        return ScrollOutcome("wheel", dy=600)

    async def cm(messages):
        return '{"reached_end": false}'

    tiles, fail, trace = asyncio.run(gg.capture_strip(cap, scr, cm, "y", {"max_v_scrolls": 3}))
    assert fail is not None and "cap (3)" in fail and "fail loud" in fail


def test_capture_strip_rejects_bad_axis():
    cap, scr, cm = _fakes([_png()], [], [])
    with pytest.raises(ValueError):
        asyncio.run(gg.capture_strip(cap, scr, cm, "z"))


def test_capture_strip_unparseable_edge_fails_loud():
    # window static -> model asked -> unparseable answer must FAIL LOUD,
    # never silently truncate the mosaic by guessing "end".
    cap, scr, cm = _fakes(
        shots=[_png(), _png()],
        scrolls=[ScrollOutcome(method="wheel_dispatched")],
        answers=["uhh, hard to say"],
    )
    tiles, fail, trace = asyncio.run(gg.capture_strip(cap, scr, cm, "y"))
    assert fail is not None and "unparseable" in fail


def test_locate_in_mosaic_pixel_is_scale_invariant():
    # cell_w/cell_h derive from the ORIGINAL tile dims, and the
    # model picks a cell by INDEX, so the page pixel is independent of any
    # fit_no_resize downscale. A tall tile (long edge > 1568 -> downscaled on the
    # wire) must map 'C11' to the SAME page pixel as the un-downscaled case.
    tall = gg.Mosaic(tiles=[
        gg.Tile(png=_png(800, 2000), page_x=0, page_y=0, width=800, height=2000)])
    res = asyncio.run(gg.locate_in_mosaic(tall, "x", _const_model("C11")))
    # cell_w=800/12=66.67, cell_h=2000/13=153.8 -> C11 = ((2.5)*66.67,(10.5)*153.8)
    assert res.ok and res.page_pixel == (166, 1615)


# ── build_mosaic + payload budget ────────────────────────────────────────────

def test_build_mosaic_ok():
    cap, scr, cm = _fakes(
        shots=[_png(), _png()],
        scrolls=[ScrollOutcome("wheel_dispatched")],
        answers=['{"reached_end": true}'],
    )
    m = asyncio.run(gg.build_mosaic(cap, scr, cm))
    assert m.ok and len(m.tiles) == 1


def test_build_mosaic_payload_budget_floored_to_scroll_cap():
    # an explicit small max_images is FLOORED to max_v_scrolls+4, so the
    # SCROLL cap governs (vertical tiles <= 1+max_v_scrolls can never exceed it).
    # 3 vertical tiles with max_images=2 must NOT trip the payload backstop.
    cap, scr, cm = _fakes(
        shots=[_png(), _png(), _png(), _png()],
        scrolls=[ScrollOutcome("wheel", dy=600),
                 ScrollOutcome("wheel", dy=600),
                 ScrollOutcome("wheel_dispatched")],
        answers=['{"reached_end": true}'],
    )
    m = asyncio.run(gg.build_mosaic(cap, scr, cm, {"max_images": 2}))
    assert m.ok and len(m.tiles) == 3  # floored budget (>=24) pre-empts the payload cap


# ── locate_in_mosaic (Phase 2a) ──────────────────────────────────────────────

def _mosaic_2tiles() -> gg.Mosaic:
    return gg.Mosaic(tiles=[
        gg.Tile(png=_png(800, 1000), page_x=0, page_y=0, width=800, height=1000),
        gg.Tile(png=_png(800, 600), page_x=0, page_y=600, width=800, height=600),
    ])


def _const_model(reply: str):
    async def cm(messages):
        return reply
    return cm


def test_locate_in_mosaic_maps_cell_to_page_pixel():
    # 12x13 grid over an 800x1000 viewport -> cell_w=66.67, cell_h=76.92.
    # 'C11' => col 2, row 10 => ((2.5)*66.67, (10.5)*76.92) = (166, 807) page-space.
    res = asyncio.run(gg.locate_in_mosaic(_mosaic_2tiles(), "the Rarely checkbox",
                                          _const_model("C11")))
    assert res.ok and res.page_pixel == (166, 807) and res.calls == 1


def test_locate_in_mosaic_not_visible_abstains():
    res = asyncio.run(gg.locate_in_mosaic(_mosaic_2tiles(), "x", _const_model("NOT_VISIBLE")))
    assert res.abstain == "NOT_VISIBLE" and res.page_pixel is None


def test_locate_in_mosaic_ambiguous_fails():
    res = asyncio.run(gg.locate_in_mosaic(_mosaic_2tiles(), "x", _const_model("AMBIGUOUS")))
    assert res.fail and not res.ok and res.abstain is None


def test_locate_in_mosaic_unparseable_fails():
    res = asyncio.run(gg.locate_in_mosaic(_mosaic_2tiles(), "x", _const_model("um, dunno")))
    assert res.fail and "unparseable" in res.fail


def test_locate_in_mosaic_empty_fails():
    res = asyncio.run(gg.locate_in_mosaic(gg.Mosaic(), "x", _const_model("C11")))
    assert res.fail == "empty mosaic"


# ── scroll_outcome_from_result adapter + window_moved ────────────────────────

@pytest.mark.parametrize("method,moved", [
    ("window", True), ("window-snap", True), ("wheel", True),
    ("container", False), ("wheel_dispatched", False), ("none", False),
])
def test_window_moved_recognizes_window_scroll_methods(method, moved):
    assert gg.ScrollOutcome(method=method).window_moved is moved


def test_scroll_outcome_from_result_window_move():
    out = gg.scroll_outcome_from_result(
        {"data": {"method": "wheel", "deltaY": 600, "deltaX": 0}})
    assert out.method == "wheel" and out.dy == 600 and out.window_moved


def test_scroll_outcome_from_result_container_static():
    out = gg.scroll_outcome_from_result({"data": {"method": "wheel_dispatched"}})
    assert not out.window_moved and out.dy == 0


def test_scroll_outcome_from_result_timeout_is_none_method():
    out = gg.scroll_outcome_from_result(None)
    assert out.method == "none" and not out.window_moved


def test_scroll_outcome_from_result_tolerates_bad_delta():
    out = gg.scroll_outcome_from_result({"data": {"method": "wheel", "deltaY": "x"}})
    assert out.dy == 0  # non-numeric delta -> 0, no crash


def test_scroll_outcome_from_result_unwrapped_shape():
    # _wait_for_message returns the UNWRAPPED data dict (method at top level).
    out = gg.scroll_outcome_from_result({"method": "wheel", "deltaY": 600})
    assert out.method == "wheel" and out.dy == 600 and out.window_moved


def test_scroll_outcome_from_result_reads_scroll_y():
    out = gg.scroll_outcome_from_result({"method": "wheel", "deltaY": -600, "scrollY": 0})
    assert out.scroll_y == 0
    assert gg.scroll_outcome_from_result({"method": "none"}).scroll_y is None


def test_scroll_to_top_stops_at_scroll_y_zero():
    # scroll up until window.scrollY == 0 (authoritative), even while the
    # window is still moving (window_moved True).
    seq = [ScrollOutcome(method="wheel", dy=-600, scroll_y=400),
           ScrollOutcome(method="wheel", dy=-400, scroll_y=0),
           ScrollOutcome(method="wheel", dy=-600, scroll_y=0)]  # extra, must NOT be used

    async def scr(direction):
        return seq.pop(0)

    asyncio.run(gg._scroll_to_top(scr, None))
    assert len(seq) == 1  # stopped right after scroll_y reached 0 (consumed 2 of 3)


def test_locate_in_mosaic_sets_tile_index():
    res = asyncio.run(gg.locate_in_mosaic(_mosaic_2tiles(), "x", _const_model("C11")))
    assert res.tile_index == 0  # row 10 falls in tile 0's row range


# ── ground_target end-to-end (REQ-548: hands off to the injected REQ-542 refine) ─

def _lenient(model_answers: list[str], refine_result):
    """Static-scroll fakes + an injected `refine` (the REQ-542 grounder stand-in).
    scroll never moves the window (loops terminate), capture returns a fixed
    frame, model answers come from the queue (edge-check -> mosaic cell), and
    `refine(crop_png, target)` returns `refine_result` (a (x,y) in crop space, or
    None)."""
    answers = list(model_answers)
    png = _png(800, 1000)

    async def cap():
        return png

    async def scr(direction):
        return ScrollOutcome(method="wheel_dispatched")  # window static

    async def cm(messages):
        return answers.pop(0) if answers else "AMBIGUOUS"

    async def refine(crop_png, target):
        return refine_result

    return cap, scr, cm, refine


def test_ground_target_end_to_end_ok():
    # REQ-548: the precise pixel comes from the injected refine (REQ-542), mapped
    # back from crop space to frame space; the result is in bounds.
    cap, scr, cm, refine = _lenient(['{"reached_end": true}', "C11"], refine_result=(10, 20))
    res = asyncio.run(gg.ground_target(cap, scr, cm, refine, "the Rarely checkbox"))
    assert res.ok and res.pixel is not None and res.frame_png is not None
    assert 0 <= res.pixel[0] < 800 and 0 <= res.pixel[1] < 1000


def test_ground_target_not_visible_abstains():
    cap, scr, cm, refine = _lenient(['{"reached_end": true}', "NOT_VISIBLE"], refine_result=(1, 1))
    res = asyncio.run(gg.ground_target(cap, scr, cm, refine, "x"))
    assert res.abstain == "NOT_VISIBLE" and res.pixel is None


def test_ground_target_refine_miss_fails():
    # mosaic + locate succeed, but the REQ-542 refine returns None on the crop.
    cap, scr, cm, refine = _lenient(['{"reached_end": true}', "C11"], refine_result=None)
    res = asyncio.run(gg.ground_target(cap, scr, cm, refine, "x"))
    assert res.fail and "refine" in res.fail and not res.ok


def test_ground_target_refine_out_of_bounds_fails_loud():
    # a crop-space pixel outside the crop must FAIL LOUD, not map to an
    # off-target frame pixel.
    cap, scr, cm, refine = _lenient(['{"reached_end": true}', "C11"], refine_result=(-5, 10))
    res = asyncio.run(gg.ground_target(cap, scr, cm, refine, "x"))
    assert res.fail and "out of crop bounds" in res.fail and not res.ok


# ── _reposition reached/not-reached ───────────────────────────────

def test_reposition_reached_when_target_in_first_view():
    async def scr(direction):
        return ScrollOutcome(method="wheel_dispatched")  # window static
    acc, reached = asyncio.run(gg._reposition(scr, target_y=500, viewport_h=1000, cfg=None))
    assert acc == 0 and reached is True  # target already visible from the top


def test_reposition_not_reached_when_window_static_and_target_deep():
    async def scr(direction):
        return ScrollOutcome(method="wheel_dispatched")  # window can't scroll
    acc, reached = asyncio.run(gg._reposition(scr, target_y=5000, viewport_h=1000, cfg=None))
    assert acc == 0 and reached is False  # deep target unreachable -> caller fails loud


def test_reposition_reached_via_window_scroll():
    calls = {"n": 0}

    async def scr(direction):
        calls["n"] += 1
        return ScrollOutcome(method="wheel", dy=600)  # window moves 600/scroll

    acc, reached = asyncio.run(gg._reposition(scr, target_y=1500, viewport_h=1000, cfg=None))
    # need target 1500 within ~90% of view: scroll once -> acc 600, 1500 <= 600+900 -> stop
    assert reached is True and acc == 600
