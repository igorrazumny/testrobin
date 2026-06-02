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
