"""REQ-545 Phase-0 tests — pure functions for the continuous-grid grounder.

Covers the additions that the mosaic engine (Phase 1) will build on:
bijective base-26 column labels, offset-aware render_grid (backward-compatible
with REQ-542), multi-letter/multi-digit parse_answer, and tile-mosaic geometry
(overlap_px, crop_fresh_strip, cell_center_px). No behavior change to the
existing single-tile REQ-542 path — guarded explicitly below.
"""
from __future__ import annotations

import pytest
from PIL import Image

from backend import grid_render as gr


# ── base-26 column labels ────────────────────────────────────────────────────

@pytest.mark.parametrize("idx,label", [
    (0, "A"), (1, "B"), (25, "Z"),
    (26, "AA"), (27, "AB"), (51, "AZ"), (52, "BA"),
    (701, "ZZ"), (702, "AAA"),
])
def test_index_to_col_label(idx, label):
    assert gr.index_to_col_label(idx) == label


def test_index_to_col_label_negative_raises():
    with pytest.raises(ValueError):
        gr.index_to_col_label(-1)


@pytest.mark.parametrize("label,idx", [
    ("A", 0), ("Z", 25), ("AA", 26), ("AB", 27), ("ZZ", 701), ("AAA", 702),
])
def test_col_label_to_index(label, idx):
    assert gr.col_label_to_index(label) == idx


def test_col_label_to_index_lowercase_and_whitespace():
    assert gr.col_label_to_index(" ab ") == 27


@pytest.mark.parametrize("bad", ["", "A1", "1", "A-", "Σ"])
def test_col_label_to_index_rejects_non_alpha(bad):
    with pytest.raises(ValueError):
        gr.col_label_to_index(bad)


def test_label_index_roundtrip():
    for idx in range(0, 800):
        assert gr.col_label_to_index(gr.index_to_col_label(idx)) == idx


# ── render_grid: REQ-542 backward compatibility + REQ-545 offsets ─────────────

def test_render_grid_geometry_preserved():
    # The grounding contract is the cell geometry, not label pixels. Defaults
    # must reproduce the REQ-542 cell_w/cell_h exactly.
    im = Image.new("RGB", (1200, 1300), (255, 255, 255))
    out, cw, ch = gr.render_grid(im, 12, 13, (0, 90, 255), (255, 255, 255))
    assert out.size == (1200, 1300)
    assert cw == 1200 / 12 and ch == 1300 / 13


def test_render_grid_does_not_mutate_input():
    im = Image.new("RGB", (300, 200), (255, 255, 255))
    before = im.tobytes()
    gr.render_grid(im, 5, 4, (0, 90, 255), (255, 255, 255))
    assert im.tobytes() == before  # operates on a copy


def test_render_grid_supports_more_than_26_cols():
    im = Image.new("RGB", (1000, 400), (255, 255, 255))
    out, cw, ch = gr.render_grid(im, 40, 5, (0, 90, 255), (0, 0, 0))
    assert out.size == (1000, 400) and cw == 25.0


def test_render_grid_offsets_render_without_error():
    im = Image.new("RGB", (600, 400), (255, 255, 255))
    out, cw, ch = gr.render_grid(im, 10, 8, (0, 90, 255), (0, 0, 0),
                                 col_start=20, row_start=50)
    assert out.size == (600, 400)


@pytest.mark.parametrize("cols,rows", [(0, 5), (5, 0), (-1, 3)])
def test_render_grid_rejects_degenerate(cols, rows):
    im = Image.new("RGB", (100, 100), (255, 255, 255))
    with pytest.raises(ValueError):
        gr.render_grid(im, cols, rows, (0, 90, 255), (0, 0, 0))


# ── parse_answer: REQ-542 compat + REQ-545 multi-letter/digit ────────────────

def test_parse_answer_single_letter_backward_compatible():
    assert gr.parse_answer("C7", 12, 13) == {"cell": (2, 6)}


def test_parse_answer_chatty_reply():
    assert gr.parse_answer("I think it's C4.", 12, 13) == {"cell": (2, 3)}


def test_parse_answer_multi_letter_column():
    assert gr.parse_answer("AA15", 30, 20) == {"cell": (26, 14)}


def test_parse_answer_multi_digit_row():
    assert gr.parse_answer("B100", 5, 120) == {"cell": (1, 99)}


def test_parse_answer_out_of_range_is_not_a_cell():
    # AA is col 26 but grid only has 12 cols -> not a valid cell; no abstain token
    assert gr.parse_answer("AA3", 12, 13) is None


def test_parse_answer_cell_first_beats_abstain_mention():
    assert gr.parse_answer("This is not AMBIGUOUS, it is C7", 12, 13) == {"cell": (2, 6)}


def test_parse_answer_abstain_token():
    assert gr.parse_answer("NOT_VISIBLE", 12, 13) == {"abstain": "NOT_VISIBLE"}


def test_parse_answer_junk_is_none():
    assert gr.parse_answer("hello world", 12, 13) is None
    assert gr.parse_answer("", 12, 13) is None


# ── tile-mosaic geometry ─────────────────────────────────────────────────────

def test_overlap_px_full_scroll_no_overlap():
    assert gr.overlap_px(900, 900) == 0


def test_overlap_px_partial_scroll():
    assert gr.overlap_px(900, 700) == 200  # edge tile: 200px duplicated


def test_overlap_px_over_scroll_clamps_to_zero():
    assert gr.overlap_px(900, 1200) == 0


@pytest.mark.parametrize("vp,delta", [(0, 100), (-5, 100), (900, -1)])
def test_overlap_px_rejects_bad_input(vp, delta):
    with pytest.raises(ValueError):
        gr.overlap_px(vp, delta)


def test_crop_fresh_strip_noop_when_no_overlap():
    im = Image.new("RGB", (100, 100))
    assert gr.crop_fresh_strip(im, 0) is im
    assert gr.crop_fresh_strip(im, -10) is im


def test_crop_fresh_strip_y_crops_top():
    im = Image.new("RGB", (100, 100))
    out = gr.crop_fresh_strip(im, 30, axis="y")
    assert out.size == (100, 70)


def test_crop_fresh_strip_x_crops_left():
    im = Image.new("RGB", (100, 100))
    out = gr.crop_fresh_strip(im, 40, axis="x")
    assert out.size == (60, 100)


def test_crop_fresh_strip_bad_axis_raises():
    im = Image.new("RGB", (100, 100))
    with pytest.raises(ValueError):
        gr.crop_fresh_strip(im, 10, axis="z")


def test_cell_center_px_basic():
    assert gr.cell_center_px(0, 0, 100.0, 50.0) == (50.0, 25.0)
    assert gr.cell_center_px(2, 3, 100.0, 50.0) == (250.0, 175.0)


def test_cell_center_px_with_tile_offset():
    # global cell (22,53) in a tile whose top-left cell is (20,50)
    assert gr.cell_center_px(22, 53, 100.0, 50.0, col_start=20, row_start=50) == (250.0, 175.0)
