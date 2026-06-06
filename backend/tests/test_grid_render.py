"""REQ-542 unit + fuzz tests for backend/grid_render.py (pure helpers)."""
from __future__ import annotations

from PIL import Image

from backend import grid_render as gr


# --- parse_answer --------------------------------------------------------

def test_parse_answer_valid_cell():
    assert gr.parse_answer("C7", 12, 13) == {"cell": (2, 6)}
    assert gr.parse_answer("j11", 12, 13) == {"cell": (9, 10)}


def test_parse_answer_chatty():
    assert gr.parse_answer("I think it's C4.", 12, 13) == {"cell": (2, 3)}
    assert gr.parse_answer("The cell is **F7**", 10, 10) == {"cell": (5, 6)}


def test_parse_answer_cell_first_beats_chatty_abstain():
    # a valid cell wins over a stray abstain word in the same reply.
    assert gr.parse_answer("This is not AMBIGUOUS, it is C7", 12, 13) == {"cell": (2, 6)}


def test_render_grid_allows_over_26_cols_req545():
    # REQ-545: the continuous grid spans past Z (AA, AB...) so >26 cols is now
    # valid (was rejected under REQ-542's single-letter contract). Degenerate
    # grids (<1) still raise — see test_grid_render_req545.py.
    out, cw, _ = gr.render_grid(Image.new("RGB", (540, 500)), 27, 10, (0, 90, 255), (0, 0, 0))
    assert out.size == (540, 500) and cw == 20.0


def test_parse_answer_abstain_tokens():
    assert gr.parse_answer("NOT_VISIBLE", 12, 13) == {"abstain": "NOT_VISIBLE"}
    assert gr.parse_answer("I'd say AMBIGUOUS here", 12, 13) == {"abstain": "AMBIGUOUS"}
    assert gr.parse_answer("WRONG_REGION", 10, 10) == {"abstain": "WRONG_REGION"}


def test_parse_answer_out_of_range_and_junk():
    assert gr.parse_answer("Z99", 12, 13) is None
    assert gr.parse_answer("", 12, 13) is None
    assert gr.parse_answer("no idea", 12, 13) is None


def test_parse_answer_fuzz_never_crashes():
    msgs = [
        "C7", "c7", " C7 ", "C7.", "cell C7", "It's C7!", "Row 7 col C", "C 7",
        "I believe the answer is C7", "**C7**", "`C7`", "C7\n", "\nC7", "answer: C7",
        "NOT_VISIBLE", "not_visible", "the target is NOT_VISIBLE", "AMBIGUOUS",
        "WRONG_REGION", "hmm", "", "   ", "42", "ZZ", "A0", "A14", "M3",
        "I cannot determine the cell", "Sorry, I can't see a grid",
        "The Clear form link is around C7 but maybe D7", "[C7]", "(C7)",
    ]
    for m in msgs:
        out = gr.parse_answer(m, 12, 13)
        assert out is None or "cell" in out or "abstain" in out


# --- color ---------------------------------------------------------------

def test_pick_contrasting_color_deterministic():
    im = Image.new("RGB", (200, 200), (251, 234, 231))  # the demo page's salmon bg
    a = gr.pick_contrasting_color(im)
    assert a == gr.pick_contrasting_color(im)            # deterministic
    assert a[0] in gr.PALETTE
    assert a[1] in ((255, 255, 255), (0, 0, 0))          # two-tone outline


def test_pick_contrasting_color_local_region_avoids_red():
    im = Image.new("RGB", (200, 200), "white")
    for x in range(90, 110):
        for y in range(90, 110):
            im.putpixel((x, y), (230, 0, 0))             # local red patch (REQ-521 case)
    stroke, _ = gr.pick_contrasting_color(im, region=(100, 100, 15))
    assert gr._contrast(stroke, (230, 0, 0)) > 100


# --- fit_no_resize -------------------------------------------------------

def test_fit_no_resize_downscales_big_image():
    out, s = gr.fit_no_resize(Image.new("RGB", (2056, 2226)), 1568, 1_150_000)
    assert s < 1.0 and max(out.size) <= 1568
    assert out.size[0] * out.size[1] <= 1_150_000 * 1.01


def test_fit_no_resize_leaves_small_image():
    out, s = gr.fit_no_resize(Image.new("RGB", (800, 600)), 1568, 1_150_000)
    assert s == 1.0 and out.size == (800, 600)


def test_render_grid_returns_cell_dims():
    im, cw, ch = gr.render_grid(Image.new("RGB", (1200, 1300)), 12, 13, (0, 90, 255), (0, 0, 0))
    assert im.size == (1200, 1300)
    assert abs(cw - 100) < 1 and abs(ch - 100) < 1


# --- REQ-552 skip-numbered named-cell zoom -------------------------------

def test_skip_label_and_format():
    assert gr.skip_label(7, 0) == 70
    assert gr.skip_label(7, 2) == 72
    assert gr.skip_label(11, 3) == 113
    assert gr.format_skip_cell(7, 2, 11, 3) == "X72Y113"


def test_skip_label_rejects_two_digit_sub():
    import pytest
    with pytest.raises(ValueError):
        gr.skip_label(7, 10)


def test_parse_skip_cell_roundtrip():
    # crop spans coarse cols 6..8, rows 10..12, 4 fine each
    got = gr.parse_skip_cell("X72Y113", 6, 3, 10, 3, 4)
    assert got == {"col_coarse": 7, "col_sub": 2, "row_coarse": 11, "row_sub": 3}


def test_parse_skip_cell_chatty_last_wins():
    # an example token in reasoning must not hijack the real answer
    got = gr.parse_skip_cell("e.g. X60Y100 — but the target is at X72Y113", 6, 3, 10, 3, 4)
    assert got == {"col_coarse": 7, "col_sub": 2, "row_coarse": 11, "row_sub": 3}


def test_parse_skip_cell_out_of_range_is_none():
    # coarse col 9 outside the 6..8 crop -> clean miss, not a wrong click
    assert gr.parse_skip_cell("X90Y110", 6, 3, 10, 3, 4) is None
    # sub-offset 5 >= fine_per_coarse 4 -> miss
    assert gr.parse_skip_cell("X75Y110", 6, 3, 10, 3, 4) is None
    assert gr.parse_skip_cell("no cell here", 6, 3, 10, 3, 4) is None


def test_skip_cell_to_crop_px_center():
    # 3 coarse cols x 3 coarse rows, 4 fine each -> 12x12 fine over a 120x120 crop
    # => fine cell 10x10. Cell X72Y113 = global col7/sub2, row11/sub3.
    # fcol = (7-6)*4+2 = 6 ; frow = (11-10)*4+3 = 7
    cw = ch = 10.0
    x, y = gr.skip_cell_to_crop_px(7, 2, 11, 3, 6, 10, cw, ch, 4)
    assert x == (6 + 0.5) * 10.0
    assert y == (7 + 0.5) * 10.0


def test_render_skip_zoom_grid_shape_and_geometry():
    crop = Image.new("RGB", (120, 120), (240, 240, 240))
    img, cw, ch, pad = gr.render_skip_zoom_grid(crop, 6, 3, 10, 3, 4, (0, 90, 255), (255, 255, 255), pad=26)
    assert img.size == (120 + 52, 120 + 52)            # padded both sides
    assert abs(cw - 10.0) < 1e-6 and abs(ch - 10.0) < 1e-6  # 120 / (3*4) fine cells
    assert pad == 26


def test_render_skip_zoom_grid_rejects_bad_fine():
    import pytest
    crop = Image.new("RGB", (60, 60), (255, 255, 255))
    with pytest.raises(ValueError):
        gr.render_skip_zoom_grid(crop, 0, 2, 0, 2, 10, (0, 90, 255), (255, 255, 255))


def test_compose_gutters_dimensions():
    body = Image.new("RGB", (200, 150), (255, 255, 255))
    left = Image.new("RGB", (40, 999), (200, 200, 200))    # row labels (height resized)
    top = Image.new("RGB", (999, 30), (180, 180, 180))     # col headers (width resized)
    out = gr.compose_gutters(body, left, top)
    assert out.size == (200 + 40, 150 + 30)


def test_compose_gutters_handles_missing_strips():
    body = Image.new("RGB", (100, 100), (255, 255, 255))
    assert gr.compose_gutters(body, None, None).size == (100, 100)


def test_content_bbox_finds_dark_region_and_blank_is_none():
    blank = Image.new("RGB", (100, 80), (255, 255, 255))
    assert gr.content_bbox(blank) is None
    im = Image.new("RGB", (100, 80), (255, 255, 255))
    for x in range(20, 40):
        for y in range(10, 30):
            im.putpixel((x, y), (0, 0, 0))
    bb = gr.content_bbox(im)
    assert bb is not None and bb[0] == 20 and bb[1] == 10 and bb[2] == 40 and bb[3] == 30


def test_compose_gutters_aligns_to_inner_not_padded_body():
    # With `inner`, the top strip aligns to the GRID columns (inset by pad),
    # not stretched across the padded body — so headers sit over their real columns.
    body = Image.new("RGB", (112, 112), "white")          # crop 60 + 26px pad each side
    top = Image.new("RGB", (60, 20), (90, 90, 90))
    out = gr.compose_gutters(body, None, top, inner=(26, 26, 60, 60))
    assert out.size == (112, 132)
    assert out.getpixel((10, 5)) == (255, 255, 255)       # left pad -> white margin
    assert out.getpixel((55, 5))[0] < 200                 # over grid columns -> header strip


def test_compose_gutters_row_alignment_to_inner():
    # Prove the LEFT (row-label) gutter aligns to the grid ROWS, not stretched
    # across the pad. A mark at the strip's center must land at the body's grid-center row.
    body = Image.new("RGB", (112, 112), "white")          # crop 60 + 26px pad each side
    for x in range(30, 80):                                # red bar at body row y=56 (inner center)
        body.putpixel((x, 56), (255, 0, 0))
    left = Image.new("RGB", (40, 60), "white")            # left strip = crop height 60
    for x in range(0, 40):                                # blue bar at strip center y=30
        left.putpixel((x, 30), (0, 0, 255))
    out = gr.compose_gutters(body, left, None, inner=(26, 26, 60, 60))
    # left resized to (40, 60) pasted at (0, 26) -> blue at y=26+30=56; body red at y=56.
    assert out.getpixel((20, 56)) == (0, 0, 255)          # row label in gutter at y=56
    assert out.getpixel((75, 56))[0] > 200                # grid row in body at the SAME y=56


def test_dark_ratio_distinguishes_theme_from_long_label():
    dark = Image.new("RGB", (200, 80), (12, 12, 12))
    assert gr.dark_ratio(dark) > 0.9
    label = Image.new("RGB", (200, 80), (255, 255, 255))         # long thin text on white
    for x in range(5, 190):
        label.putpixel((x, 40), (0, 0, 0))
    assert gr.dark_ratio(label) < 0.1                            # low -> NOT a dark theme


def test_parse_skip_cell_reversed_order():
    # A reversed Y..X.. reply still grounds (range-validated).
    got = gr.parse_skip_cell("Y113X72", 6, 3, 10, 3, 4)
    assert got == {"col_coarse": 7, "col_sub": 2, "row_coarse": 11, "row_sub": 3}
    # but a reversed pair that is out of range is still rejected
    assert gr.parse_skip_cell("Y110X90", 6, 3, 10, 3, 4) is None


def test_parse_skip_cell_reversed_out_of_range_row_rejected():
    # A reversed reply whose ROW is out of range is still rejected.
    assert gr.parse_skip_cell("Y200X70", 6, 3, 10, 3, 4) is None
    # and the WARN trace fires when the reversed fallback rescues a valid pair
    tr = []
    assert gr.parse_skip_cell("Y113X72", 6, 3, 10, 3, 4, trace=tr) is not None
    assert any("reversed" in t for t in tr)


def test_parse_skip_cell_rejects_bad_fine_per_coarse():
    import pytest
    with pytest.raises(ValueError):
        gr.parse_skip_cell("X70Y110", 6, 3, 10, 3, 10)


# --- REQ-556 parent-anchored refine grid ---------------------------------

def test_render_refine_grid_pads_and_fine_dims():
    # crop 240x260, 3 coarse cols x 3 coarse rows, fine=4 -> 12x12 fine cells; canvas grows by 2*pad.
    crop = Image.new("RGB", (240, 260), "white")
    canvas, fcw, fch, pad = gr.render_refine_grid(crop, 6, 3, 6, 3, 4, (0, 180, 0), (0, 0, 0))
    assert canvas.size == (240 + 2 * pad, 260 + 2 * pad)
    assert abs(fcw - 240 / 12) < 1e-6 and abs(fch - 260 / 12) < 1e-6


def test_refine_cell_to_crop_px_maps_center():
    # cell H8 (col 7, coarse-row idx 7) fine (2,1), crop spanning col_lo=6,row_lo=6, fine=4.
    cell = {"col": 7, "row": 7, "fcol": 2, "frow": 1}
    fcw, fch = 20.0, 20.0
    px, py = gr.refine_cell_to_crop_px(cell, 6, 6, fcw, fch, 4)
    # global fine col = (7-6)*4+2 = 6 -> center (6+0.5)*20 = 130; fine row = (7-6)*4+1 = 5 -> 110
    assert px == 130.0 and py == 110.0


def test_render_refine_grid_rejects_bad_fine():
    crop = Image.new("RGB", (40, 40), "white")
    for bad in (0, 10):
        try:
            gr.render_refine_grid(crop, 0, 1, 0, 1, bad, (0, 180, 0), (0, 0, 0))
            assert False, "expected ValueError"
        except ValueError:
            pass
