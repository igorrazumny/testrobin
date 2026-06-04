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
                col_start: int = 0, row_start: int = 0, y_offset_px: float = 0.0):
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

    for c in range(cols + 1):
        x = int(c * cw)
        line((x, 0), (x, H))
    for c in range(cols):
        t = index_to_col_label(col_start + c)
        f = _col_font(t)
        tw = d.textlength(t, font=f)
        label(int((c + 0.5) * cw - tw / 2), 3, t, f)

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
