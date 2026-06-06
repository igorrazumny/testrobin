"""REQ-542 / REQ-545: rendering + parsing utilities for grid-select grounding.

Pure, side-effect-free helpers used by the grounders: adaptive two-tone
contrast color, no-API-downscale sizing, labeled grid overlay, and robust
model-reply parsing. REQ-545 adds the continuous-grid primitives — bijective
base-26 column labels (past Z -> AA), offset-aware `render_grid`, multi-letter
tolerant `parse_answer`, and tile-mosaic geometry (`overlap_px`,
`crop_fresh_strip`, `cell_center_px`). Kept separate from the orchestrator so
each stays small and independently testable.
"""
from __future__ import annotations

import base64
import io
import math
import re

from PIL import Image, ImageDraw, ImageFont

# Saturated palette — deliberately NO black/white (they collide with text); the
# two-tone outline guarantees the light/dark edge. "Adaptive but simple" per
# REQ-542: small candidate set + max-min-contrast pick (not heavy k-means).
PALETTE: list[tuple[int, int, int]] = [
    (0, 90, 255),    # blue
    (225, 0, 225),   # magenta
    (0, 170, 0),     # green
    (255, 140, 0),   # orange
    (0, 200, 200),   # cyan
    (245, 225, 0),   # yellow
]

ABSTAIN_TOKENS = ("NOT_VISIBLE", "AMBIGUOUS", "WRONG_REGION")


def index_to_col_label(idx: int) -> str:
    """0-based column index -> spreadsheet label (REQ-545 continuous grid).
    0->A, 25->Z, 26->AA, 27->AB. Bijective base-26 so a single global grid can
    span more than 26 columns across tiles, matching the spreadsheet addressing
    frontier models are trained on."""
    if idx < 0:
        raise ValueError(f"column index must be >= 0, got {idx}")
    num = idx + 1
    label = ""
    while num > 0:
        num, rem = divmod(num - 1, 26)
        label = chr(65 + rem) + label
    return label


def col_label_to_index(label: str) -> int:
    """Inverse of index_to_col_label: 'A'->0, 'Z'->25, 'AA'->26. Raises on a
    non-alphabetic label."""
    s = label.strip().upper()
    if not s or not all("A" <= c <= "Z" for c in s):
        raise ValueError(f"not a column label: {label!r}")
    num = 0
    for c in s:
        num = num * 26 + (ord(c) - 64)
    return num - 1


def _luminance(c: tuple[int, int, int]) -> float:
    return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]


def _contrast(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    """Redmean perceptual color distance (cheap, good-enough approximation)."""
    rm = (a[0] + b[0]) / 2.0
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return math.sqrt((2 + rm / 256) * dr * dr + 4 * dg * dg + (2 + (255 - rm) / 256) * db * db)


def _dominant_colors(im: Image.Image, k: int = 5) -> list[tuple[int, int, int]]:
    """A few representative colors of `im` (downsample + quantize). Cheap."""
    small = im.convert("RGB").resize((48, 48))
    q = small.quantize(colors=k)
    pal = q.getpalette() or []
    counts = sorted(q.getcolors() or [], reverse=True)
    out = [(pal[i * 3], pal[i * 3 + 1], pal[i * 3 + 2]) for _, i in counts]
    return out or [(255, 255, 255)]


def pick_contrasting_color(im: Image.Image, region: tuple[int, int, int] | None = None):
    """Return (stroke_rgb, outline_rgb) contrasting the image's prevailing
    colors. Deterministic. `region`=(cx,cy,radius) samples a LOCAL patch (the
    confirmation marker — REQ-521 red-on-red fix); None = whole image (grid).
    Outline = opposite-luminance edge so the stroke is legible over both light
    backgrounds and dark text."""
    if region is not None:
        cx, cy, r = region
        patch = im.crop((max(0, cx - r), max(0, cy - r), cx + r, cy + r))
        sample = patch if patch.width and patch.height else im
    else:
        sample = im
    doms = _dominant_colors(sample)
    stroke = max(PALETTE, key=lambda col: min(_contrast(col, d) for d in doms))
    outline = (255, 255, 255) if _luminance(stroke) < 128 else (0, 0, 0)
    return stroke, outline


def fit_no_resize(im: Image.Image, max_long: int, max_mp: int) -> tuple[Image.Image, float]:
    """Downscale `im` so the Anthropic API will NOT re-resize it (long edge
    <= max_long AND area <= max_mp). Returns (resized, scale) with
    scale = resized_dim / original_dim (<= 1.0). scale stays internal to the
    coarse pass and must never reach `_to_css` (no double-scaling)."""
    w, h = im.size
    s = min(1.0, max_long / max(w, h), math.sqrt(max_mp / (w * h)))
    if s >= 1.0:
        return im, 1.0
    return im.resize((max(1, int(w * s)), max(1, int(h * s)))), s


def overlap_px(viewport_dim: int, scroll_delta: int) -> int:
    """REQ-545 tile mosaic: overlap (px) between two consecutive tiles after a
    scroll of `scroll_delta` within a `viewport_dim`-sized window. The fresh
    (non-duplicated) strip of the new tile is `viewport_dim - overlap`. A
    full-viewport scroll => 0 overlap; a partial (edge) scroll => positive
    overlap to crop off the region already shown by the previous tile."""
    if viewport_dim <= 0:
        raise ValueError(f"viewport_dim must be > 0, got {viewport_dim}")
    if scroll_delta < 0:
        raise ValueError(f"scroll_delta must be >= 0, got {scroll_delta}")
    return max(0, viewport_dim - scroll_delta)


def crop_fresh_strip(im: Image.Image, overlap: int, axis: str = "y") -> Image.Image:
    """Crop the leading `overlap` px off `im` along `axis` ('y' = top, 'x' =
    left) so the returned strip holds only content not already shown by the
    previous tile (REQ-545 fractional-last-tile dedupe). overlap <= 0 returns
    the image unchanged; an overlap >= the dimension yields an empty crop guard."""
    if overlap <= 0:
        return im
    w, h = im.size
    if axis == "y":
        return im.crop((0, min(overlap, h - 1), w, h))
    if axis == "x":
        return im.crop((min(overlap, w - 1), 0, w, h))
    raise ValueError(f"axis must be 'x' or 'y', got {axis!r}")


def cell_center_px(col_idx: int, row_idx: int, cell_w: float, cell_h: float,
                   col_start: int = 0, row_start: int = 0) -> tuple[float, float]:
    """Pixel center of GLOBAL cell (col_idx,row_idx) within a tile whose
    top-left cell is (col_start,row_start). Pure geometry — the caller adds the
    tile's page/viewport offset to get an actionable coordinate (REQ-545)."""
    return ((col_idx - col_start + 0.5) * cell_w,
            (row_idx - row_start + 0.5) * cell_h)


def _font(size: int):
    for p in ("/System/Library/Fonts/Supplemental/Arial Bold.ttf",
              "/System/Library/Fonts/Helvetica.ttc",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


def render_grid(im: Image.Image, cols: int, rows: int,
                color: tuple[int, int, int], outline: tuple[int, int, int],
                col_start: int = 0, row_start: int = 0, y_offset_px: float = 0.0,
                x_offset_px: float = 0.0):
    """Draw a two-tone labeled grid on a COPY of `im`. Returns (gridded,
    cell_w, cell_h). Two-tone = outline underlay + color overlay so it stays
    visible over any background (REQ-542).

    REQ-545: labels are GLOBAL/continuous — `col_start`/`row_start` offset the
    cell labels so a tile shows its real position in the page-wide grid
    (col A.. extends past Z to AA/AB via index_to_col_label; rows 1..). With
    the defaults (0,0) the output matches the REQ-542 single-tile behavior;
    column labels shrink to fit only when multi-letter.

    REQ-549: `y_offset_px` shifts the HORIZONTAL grid up by that many pixels so
    the rows anchor to absolute document-Y. The tile top sits `y_offset_px` into
    row `row_start`; the first interior gridline is at `ch - y_offset_px`, and a
    partial band appears at the top (row `row_start`) and bottom. Use it with
    rows = ceil((H + y_offset_px)/ch) so the whole tile is covered. With the
    default 0.0 the rendering is byte-identical to the REQ-542 path."""
    if cols < 1 or rows < 1:
        raise ValueError(f"grid must be >= 1 col x >= 1 row, got {cols}x{rows}")
    im = im.convert("RGB").copy()
    W, H = im.size
    cw, ch = W / cols, H / rows
    d = ImageDraw.Draw(im)
    # Row labels keep the REQ-542 size (left margin has room). Column labels are
    # width-constrained by the cell, so multi-letter labels (AA, AB) shrink.
    row_f = _font(max(12, int(cw * 0.30)))

    def _col_font(text: str):
        base = cw * 0.30
        if len(text) > 1:
            base = min(base, cw * 0.55 / len(text))
        return _font(max(10, int(base)))

    def line(p0, p1):
        d.line([(p0[0] - 1, p0[1] - 1), (p1[0] - 1, p1[1] - 1)], fill=outline, width=4)
        d.line([p0, p1], fill=color, width=2)

    def label(x, y, t, f):
        d.text((x, y), t, fill=outline, font=f)
        d.text((x - 1, y - 1), t, fill=color, font=f)

    if x_offset_px == 0.0:
        # REQ-542 column path — unchanged (byte-identical at the default).
        for c in range(cols + 1):
            x = int(c * cw)
            line((x, 0), (x, H))
        for c in range(cols):
            t = index_to_col_label(col_start + c)
            f = _col_font(t)
            tw = d.textlength(t, font=f)
            label(int((c + 0.5) * cw - tw / 2), 3, t, f)
    else:
        # REQ-554 continuous-column path: interior vertical lines anchored to absolute
        # doc-X (shifted left by x_offset_px), plus the image-edge borders at x=0 and x=W.
        # Mirror of the y_offset row path so columns continue across horizontal moves.
        line((0, 0), (0, H))
        line((W - 1, 0), (W - 1, H))   # x=W is off-image (valid cols 0..W-1), mirror of y
        for b in range(cols + 1):
            x = int(b * cw - x_offset_px)
            if 0 < x < W:
                line((x, 0), (x, H))
        for b in range(cols + 1):
            band_l = b * cw - x_offset_px
            band_r = (b + 1) * cw - x_offset_px
            # Only label a column whose VISIBLE width is at least half a cell — skip a
            # thin edge sliver, whose label would clutter/confuse without a usable click region.
            if min(W, band_r) - max(0, band_l) >= cw * 0.5:
                t = index_to_col_label(col_start + b)
                f = _col_font(t)
                tw = d.textlength(t, font=f)
                cx = (b + 0.5) * cw - x_offset_px
                lx = min(max(2, int(cx - tw / 2)), W - int(tw) - 2)
                label(lx, 3, t, f)

    if y_offset_px == 0.0:
        # REQ-542 path — unchanged.
        for r in range(rows + 1):
            y = int(r * ch)
            line((0, y), (W, y))
        for r in range(rows):
            label(4, int((r + 0.5) * ch) - 12, str(row_start + r + 1), row_f)
        return im, cw, ch

    # REQ-549 continuous-grid path: interior lines anchored to absolute doc-Y
    # (shifted up by y_offset_px), plus the image-edge borders at y=0 and y=H.
    line((0, 0), (W, 0))
    line((0, H - 1), (W, H - 1))   # y=H is off-image (valid rows 0..H-1)
    # Bands b=0..rows: b=0 is the PARTIAL top band (row_start), b=rows is the
    # PARTIAL bottom band. With ch = H/rows and 0 < y_offset_px < ch, band b=rows
    # always has band_top = H - y_offset_px < H (visible) and band b=rows+1 always
    # has band_top = H + ch - y_offset_px > H (invisible) — so range(rows+1) paints
    # EXACTLY the visible bands and never advertises a label beyond the last one
    # (keeps the painted max label aligned with the caller's row_hi).
    for b in range(rows + 1):
        y = int(b * ch - y_offset_px)
        if 0 < y < H:
            line((0, y), (W, y))
    # Label EVERY band that intersects the tile — including the partial top/bottom
    # bands, whose centers may fall outside [0,H]. Labeling by center alone
    # left the bottom partial band unlabeled when the offset was < half a cell.
    # Clamp the label position into the image.
    for b in range(rows + 1):
        band_top = b * ch - y_offset_px
        band_bot = (b + 1) * ch - y_offset_px
        if band_bot > 0 and band_top < H:                 # band is visible at all
            cy = (b + 0.5) * ch - y_offset_px
            ly = min(max(2, int(cy) - 12), H - 14)
            label(4, ly, str(row_start + b + 1), row_f)
    return im, cw, ch


# ---------------------------------------------------------------------------
# REQ-552: skip-numbered named-cell ZOOM grid (supersedes REQ-549 mechanic-8).
# One continuous plane: each COARSE Level-1 cell owns a block of `fine_per_coarse`
# fine sub-cells. The label of a fine cell is `coarse_index*10 + fine_sub` ("skip
# by ten, use the first few"), so the coarse lines a Level-1 grid shows (..70, 80,
# 90..) and the fine lines a zoom reveals (..70, 71, 72.. 80..) are the SAME plane
# at two densities — the zoom is inherently relatable to the mosaic. The model
# emits ONE cell token like `X72Y113`; coarse lines render BOLD, revealed fine
# lines THIN (one colour, one system). 4-side axis labels (X top+bottom, Y
# left+right) keep the visual trace short. fine_per_coarse must be <= 9 so the
# sub-digit never carries into the tens (the coarse index).
# ---------------------------------------------------------------------------
_SKIP_CELL_RE = re.compile(r"X\s*([0-9]{1,4})\s*Y\s*([0-9]{1,4})", re.IGNORECASE)
# Accept a reversed `Y<row>X<col>` too — natural-language order is arbitrary and
# a VLM may emit Y before X. Range validation still rejects a genuinely wrong pair, so this
# only rescues a correctly-valued reply in the other order (never loosens the bounds check).
_SKIP_CELL_RE_REV = re.compile(r"Y\s*([0-9]{1,4})\s*X\s*([0-9]{1,4})", re.IGNORECASE)


def skip_label(coarse_idx: int, fine_sub: int) -> int:
    """Global skip-number label for a fine sub-cell: coarse*10 + sub."""
    if not 0 <= fine_sub <= 9:
        raise ValueError(f"fine_sub must be 0..9 (one digit), got {fine_sub}")
    return coarse_idx * 10 + fine_sub


def format_skip_cell(col_coarse: int, col_sub: int, row_coarse: int, row_sub: int) -> str:
    """The single token the model emits, e.g. 'X72Y113'."""
    return f"X{skip_label(col_coarse, col_sub)}Y{skip_label(row_coarse, row_sub)}"


def parse_skip_cell(text: str, col_coarse_lo: int, n_cols_coarse: int,
                    row_coarse_lo: int, n_rows_coarse: int,
                    fine_per_coarse: int, trace: list | None = None) -> dict | None:
    """Parse a reply into {'col_coarse','col_sub','row_coarse','row_sub'} (global
    coarse indices + sub-offset) or None. Forgiving: finds the LAST `X..Y..` token
    in chatty text. Validates the coarse index is within the rendered crop and the
    sub-offset is within [0, fine_per_coarse) so an out-of-grid hallucination is a
    clean miss, not a wrong click.

    Deliberate strictness (REQ-552): we REQUIRE the `X<col>Y<row>` order and
    REJECT (None) anything malformed or out-of-range rather than guessing, because a
    mis-grounded click is worse than a re-ask. The caller's bounded retry (then the
    nav-level fail-loud) handles a transient bad reply. `last-wins` mirrors the nav
    parser so an example token inside chain-of-thought reasoning can't hijack the final
    answer. If a specific VLM is observed reversing the order, add a `Y..X..` fallback
    HERE (one place) — do not loosen the range validation."""
    if not text:
        return None
    # The skip label packs sub-offset into the units place (coarse*10+sub), so the
    # divmod-10 decode below REQUIRES fine_per_coarse <= 9. Assert it here (decoupled from the
    # renderer's own check) so a bad config fails loud rather than colliding indices silently.
    if not 1 <= fine_per_coarse <= 9:
        raise ValueError(f"parse_skip_cell needs fine_per_coarse in 1..9, got {fine_per_coarse}")

    def _validate(cx: int, cy: int) -> dict | None:
        col_coarse, col_sub = divmod(cx, 10)
        row_coarse, row_sub = divmod(cy, 10)
        if not (col_coarse_lo <= col_coarse < col_coarse_lo + n_cols_coarse
                and row_coarse_lo <= row_coarse < row_coarse_lo + n_rows_coarse
                and 0 <= col_sub < fine_per_coarse and 0 <= row_sub < fine_per_coarse):
            return None
        return {"col_coarse": col_coarse, "col_sub": col_sub,
                "row_coarse": row_coarse, "row_sub": row_sub}

    # Prefer the canonical X..Y.. order (last-wins so an example token can't hijack); fall
    # back to a reversed Y..X.. reply. Both go through the SAME range validation.
    m = list(_SKIP_CELL_RE.finditer(text))
    if m:
        got = _validate(int(m[-1].group(1)), int(m[-1].group(2)))
        if got:
            return got
    mr = list(_SKIP_CELL_RE_REV.finditer(text))
    if mr:
        got = _validate(int(mr[-1].group(2)), int(mr[-1].group(1)))    # (col=X, row=Y)
        if got and trace is not None:
            # The model ignored the canonical X..Y.. example — rescued, but trace
            # it so persistent order-reversal (model degradation) is observable.
            trace.append(f"WARN: zoom reply used reversed Y..X.. order ({text!r}) — rescued")
        return got
    return None


def skip_cell_to_crop_px(col_coarse: int, col_sub: int, row_coarse: int, row_sub: int,
                         col_coarse_lo: int, row_coarse_lo: int,
                         cell_w: float, cell_h: float, fine_per_coarse: int) -> tuple[float, float]:
    """Center pixel (in the CROP's own space — gutters/padding are display-only) of
    the named fine cell. `cell_w/h` are FINE-cell dims."""
    fcol = (col_coarse - col_coarse_lo) * fine_per_coarse + col_sub
    frow = (row_coarse - row_coarse_lo) * fine_per_coarse + row_sub
    return ((fcol + 0.5) * cell_w, (frow + 0.5) * cell_h)


def render_skip_zoom_grid(crop: Image.Image, col_coarse_lo: int, n_cols_coarse: int,
                          row_coarse_lo: int, n_rows_coarse: int, fine_per_coarse: int,
                          color: tuple[int, int, int], outline: tuple[int, int, int],
                          pad: int = 26):
    """Draw the skip-numbered fine grid on `crop` with 4-side axis labels in a
    `pad`-px margin. Returns (image, cell_w, cell_h, pad) where cell_w/h are FINE
    cell dims in CROP space (the pad is display-only; click mapping uses crop
    coords). Coarse lines (sub==0) are bold, revealed fine lines thin — one colour."""
    if fine_per_coarse < 1 or fine_per_coarse > 9:
        raise ValueError(f"fine_per_coarse must be 1..9, got {fine_per_coarse}")
    crop = crop.convert("RGB")
    W, H = crop.size
    n_fc, n_fr = n_cols_coarse * fine_per_coarse, n_rows_coarse * fine_per_coarse
    cw, ch = W / n_fc, H / n_fr
    canvas = Image.new("RGB", (W + 2 * pad, H + 2 * pad), (255, 255, 255))
    canvas.paste(crop, (pad, pad))
    d = ImageDraw.Draw(canvas)
    f = _font(13)

    def line(p0, p1, bold):
        d.line([(p0[0] - 1, p0[1] - 1), (p1[0] - 1, p1[1] - 1)], fill=outline,
               width=5 if bold else 3)
        d.line([p0, p1], fill=color, width=3 if bold else 1)

    def label(x, y, t):
        d.text((x, y), t, fill=outline, font=f)
        d.text((x - 1, y - 1), t, fill=color, font=f)

    # vertical lines + X labels (top & bottom margins)
    for fc in range(n_fc + 1):
        x = pad + int(fc * cw)
        bold = (fc % fine_per_coarse == 0)
        line((x, pad), (x, pad + H), bold)
        if fc < n_fc:
            t = str(skip_label(col_coarse_lo + fc // fine_per_coarse, fc % fine_per_coarse))
            lx = pad + int((fc + 0.5) * cw) - int(d.textlength(t, font=f) / 2)
            label(lx, max(0, pad - 16), t)
            label(lx, pad + H + 3, t)
    # horizontal lines + Y labels (left & right margins)
    for fr in range(n_fr + 1):
        y = pad + int(fr * ch)
        bold = (fr % fine_per_coarse == 0)
        line((pad, y), (pad + W, y), bold)
        if fr < n_fr:
            t = str(skip_label(row_coarse_lo + fr // fine_per_coarse, fr % fine_per_coarse))
            ly = pad + int((fr + 0.5) * ch) - 7
            label(2, ly, t)
            label(pad + W + 3, ly, t)
    return canvas, cw, ch, pad


# ---------------------------------------------------------------------------
# REQ-556: PARENT-ANCHORED refine grid. Unlike the skip-numbered zoom (X70..),
# this labels the coarse cells with the SAME mosaic identity the agent named —
# column LETTER on the X axis, row NUMBER on the Y axis (e.g. "H8") — and adds a
# fine sub-grid inside each coarse cell. A fine cell reply is the parent cell plus
# an appended precision suffix: "<COL><ROW>.<fcol><frow>" e.g. "H8.21". This keeps
# the parent identity visible/dominant (Amnesia Test: you can name "H8" from the
# zoom image alone) with no cryptic re-coding — satisfying REQ-556 criteria 1, 2, 5.
# ---------------------------------------------------------------------------
# REQ-556: the trailing `(?!\s*[0-9])` rejects a 3rd fine digit so a reply like
# "H8.213" FAILS the parse (clean miss -> re-ask/fail-loud) instead of silently truncating to
# fcol=2,frow=1 and clicking the wrong sub-cell. Fine offsets are single digits by construction
# (fine <= 9), so two fine digits is the only valid form.
_REFINE_CELL_RE = re.compile(
    r"([A-Z]{1,3})\s*([0-9]{1,4})\s*[._\-: ]\s*([0-9])\s*[._\-,: ]?\s*([0-9])(?!\s*[0-9])",
    re.IGNORECASE)


def parse_refine_cell(text: str, col_lo: int, n_cols: int, row_lo: int, n_rows: int,
                      fine: int, trace: list | None = None) -> dict | None:
    """Parse a parent-anchored refine reply '<COL><ROW>.<fcol><frow>' (e.g. 'H8.21')
    -> {'col' (0-based col idx), 'row' (0-based coarse row idx), 'fcol', 'frow'} or None.
    Forgiving + last-wins; validates the coarse
    cell is within the rendered crop span and the fine offsets are in [0, fine), so an
    out-of-grid hallucination is a clean miss, not a wrong click. `row` is returned as a
    0-based coarse index (the model types the 1-based mosaic label; we subtract 1)."""
    if not text:
        return None
    cells: dict = {}
    for m in _REFINE_CELL_RE.finditer(text):
        try:
            col_idx = col_label_to_index(m.group(1).upper())
        except ValueError:
            continue
        row_idx = int(m.group(2)) - 1                 # mosaic row labels are 1-based
        fcol, frow = int(m.group(3)), int(m.group(4))
        if (col_lo <= col_idx < col_lo + n_cols and row_lo <= row_idx < row_lo + n_rows
                and 0 <= fcol < fine and 0 <= frow < fine):
            cells[(col_idx, row_idx, fcol, frow)] = {
                "col": col_idx, "row": row_idx, "fcol": fcol, "frow": frow}
    # REQ-556: align with parse_grid_cell (REQ-555) — require EXACTLY ONE distinct valid
    # cell. Multiple distinct cells (e.g. "between H8.21 and H8.22") are AMBIGUOUS -> None (fail
    # loud / re-ask), never last-wins. A single answer repeated collapses to one.
    if len(cells) != 1 and trace is not None and len(cells) > 1:
        trace.append(f"refine: {len(cells)} distinct cells -> ambiguous, None")
    return next(iter(cells.values())) if len(cells) == 1 else None


def refine_cell_to_crop_px(cell: dict, col_lo: int, row_lo: int,
                           fine_cw: float, fine_ch: float, fine: int) -> tuple[float, float]:
    """Center pixel (CROP space; pad is display-only) of the named fine sub-cell."""
    fcol = (cell["col"] - col_lo) * fine + cell["fcol"]
    frow = (cell["row"] - row_lo) * fine + cell["frow"]
    return ((fcol + 0.5) * fine_cw, (frow + 0.5) * fine_ch)


def render_refine_grid(crop: Image.Image, col_lo: int, n_cols: int, row_lo: int, n_rows: int,
                       fine: int, color: tuple[int, int, int], outline: tuple[int, int, int],
                       pad: int = 30):
    """Draw the parent-anchored refine grid on `crop` with 4-side axis labels in a `pad`-px
    margin. Coarse columns are labeled with the mosaic LETTER (A,B,..), coarse rows with the
    mosaic NUMBER (1-based) — BOLD lines; fine subdivisions are THIN with small 0..fine-1
    sub-indices, so a fine cell reads as e.g. 'H8.21'. Returns (image, fine_cw, fine_ch, pad)
    where fine_cw/ch are FINE cell dims in CROP space."""
    if fine < 1 or fine > 9:
        raise ValueError(f"fine must be 1..9, got {fine}")
    crop = crop.convert("RGB")
    W, H = crop.size
    n_fc, n_fr = n_cols * fine, n_rows * fine
    cw, ch = W / n_fc, H / n_fr
    canvas = Image.new("RGB", (W + 2 * pad, H + 2 * pad), (255, 255, 255))
    canvas.paste(crop, (pad, pad))
    d = ImageDraw.Draw(canvas)
    f_coarse = _font(17)
    f_fine = _font(10)

    def line(p0, p1, bold):
        d.line([(p0[0] - 1, p0[1] - 1), (p1[0] - 1, p1[1] - 1)], fill=outline,
               width=5 if bold else 3)
        d.line([p0, p1], fill=color, width=3 if bold else 1)

    def label(x, y, t, fnt):
        d.text((x, y), t, fill=outline, font=fnt)
        d.text((x - 1, y - 1), t, fill=color, font=fnt)

    # vertical lines + X labels: coarse=LETTER (mosaic), fine=sub-index
    for fc in range(n_fc + 1):
        x = pad + int(fc * cw)
        bold = (fc % fine == 0)
        line((x, pad), (x, pad + H), bold)
        if fc < n_fc:
            sub = fc % fine
            if sub == 0:                              # coarse cell start: big column letter
                t = index_to_col_label(col_lo + fc // fine)
                cx = pad + int((fc + fine / 2.0) * cw) - int(d.textlength(t, font=f_coarse) / 2)
                label(cx, 2, t, f_coarse)
                label(cx, pad + H + pad - 20, t, f_coarse)
            t2 = str(sub)                             # fine sub-index under every fine column
            lx = pad + int((fc + 0.5) * cw) - int(d.textlength(t2, font=f_fine) / 2)
            label(lx, pad - 13, t2, f_fine)
            label(lx, pad + H + 3, t2, f_fine)
    # horizontal lines + Y labels: coarse=NUMBER (mosaic, 1-based), fine=sub-index
    for fr in range(n_fr + 1):
        y = pad + int(fr * ch)
        bold = (fr % fine == 0)
        line((pad, y), (pad + W, y), bold)
        if fr < n_fr:
            sub = fr % fine
            if sub == 0:                              # coarse cell start: big row number
                t = str(row_lo + fr // fine + 1)      # +1: mosaic row labels are 1-based
                cy = pad + int((fr + fine / 2.0) * ch) - 9
                label(2, cy, t, f_coarse)
                label(pad + W + pad - 18, cy, t, f_coarse)
            t2 = str(sub)
            ly = pad + int((fr + 0.5) * ch) - 6
            label(pad - 11, ly, t2, f_fine)
            label(pad + W + 3, ly, t2, f_fine)
    return canvas, cw, ch, pad


def content_bbox(im: Image.Image, bg: int = 235) -> tuple[int, int, int, int] | None:
    """Bounding box (x0,y0,x1,y1) of non-background (darker than `bg`) content in
    `im`, or None if blank. Used to tightly bound a label gutter to the actual text
    (vision-only: the form's label column is the only dark content left of a matrix,
    so this crops away the empty margin without knowing the layout).

    LIMITATION (REQ-552 / r2 #4): `bg=235` assumes DARK text on a LIGHT
    background (the common web-form case the demo targets). On a DARK theme (light text
    on dark) every pixel is darker than `bg`, so the mask is all-on and the bbox is the
    WHOLE frame → no trimming. This is NOT a safe no-op: the caller's untrimmed strip can
    then dominate the zoom image (the very bug commit edf40f0 fixed), so the caller
    traces a loud WARN when it falls back. Labels are still PRESENT (never a wrong click),
    but the layout degrades. A theme-adaptive threshold (sample the page/modal background)
    is the follow-up when dark-theme forms enter scope."""
    mask = im.convert("L").point(lambda p: 255 if p < bg else 0)
    return mask.getbbox()


def dark_ratio(im: Image.Image, bg: int = 235) -> float:
    """Fraction (0..1) of pixels darker than `bg`. Distinguishes a dark THEME (most
    pixels dark → bbox spans the whole strip and is meaningless) from a long text
    LABEL on a light background (few dark pixels, just a wide bbox). The gutter
    fallback uses this to DROP the former but KEEP/trim the latter (a 90%-
    width bbox heuristic wrongly dropped verbose row labels — the very case we fix)."""
    mask = im.convert("L").point(lambda p: 255 if p < bg else 0)
    dark = mask.histogram()[255]
    total = im.width * im.height
    return dark / total if total else 0.0


def compose_gutters(body: Image.Image, left_strip: Image.Image | None,
                    top_strip: Image.Image | None,
                    inner: tuple[int, int, int, int] | None = None) -> Image.Image:
    """REQ-552 matrix fix: paste the form's ROW-label column (left) and
    COLUMN-header row (top) — cropped from the ORIGINAL frame at the SAME Y/X range
    as the zoom — as gutters so the model grounds the cell by NAME. Strips are
    display-only context; click coordinates are unaffected.

    `inner` = (x, y, w, h) of the GRID-content rect WITHIN `body` (the body is padded
    by render_skip_zoom_grid). The row labels are aligned to the grid rows and the
    column headers to the grid columns by pasting each strip over `inner`'s span —
    NOT stretched across the padding (stretching the top strip over the
    pad shifted headers off their columns). With each strip cropped at the grid's
    own Y/X range, the resize is a near-no-op, so text isn't distorted either."""
    ix, iy, iw, ih = inner if inner else (0, 0, body.width, body.height)
    gw = left_strip.width if left_strip else 0
    gh = top_strip.height if top_strip else 0
    canvas = Image.new("RGB", (body.width + gw, body.height + gh), (255, 255, 255))
    if top_strip is not None:                       # align over the grid COLUMNS (x: ix..ix+iw)
        canvas.paste(top_strip.resize((iw, gh)), (gw + ix, 0))
    if left_strip is not None:                      # align over the grid ROWS (y: iy..iy+ih)
        canvas.paste(left_strip.resize((gw, ih)), (0, gh + iy))
    canvas.paste(body, (gw, gh))
    return canvas


def b64_png(im: Image.Image) -> str:
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def parse_answer(text: str, cols: int, rows: int) -> dict | None:
    """Parse a model reply into {"cell":(col_idx,row_idx)} (0-based),
    {"abstain": TOKEN}, or None for junk. Robust to chatty replies
    ("I think it's C4."), lowercase, and stray punctuation."""
    if not text:
        return None
    up = text.strip().upper()
    # check for a valid in-range CELL first, so a chatty reply like
    # "This is not AMBIGUOUS, it is C7" yields C7 rather than a false abstain.
    # REQ-545: labels may be multi-letter (AA..) and rows multi-digit (100..).
    m = re.search(r"\b([A-Z]{1,3})\s*([0-9]{1,3})\b", up)
    if m:
        try:
            col = col_label_to_index(m.group(1))
        except ValueError:
            col = -1
        row = int(m.group(2)) - 1
        if 0 <= col < cols and 0 <= row < rows:
            return {"cell": (col, row)}
    for tok in ABSTAIN_TOKENS:
        if tok in up:
            return {"abstain": tok}
    return None
