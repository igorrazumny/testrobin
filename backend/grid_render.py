"""REQ-542: rendering + parsing utilities for grid-select click grounding.

Pure, side-effect-free helpers used by `grid_grounding.locate_click_target`:
adaptive two-tone contrast color, no-API-downscale sizing, labeled grid
overlay, and robust model-reply parsing. Kept separate from the orchestrator
so each stays small and independently testable.
"""
from __future__ import annotations

import base64
import io
import math
import re
import string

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
                color: tuple[int, int, int], outline: tuple[int, int, int]):
    """Draw a two-tone labeled grid (cols A.., rows 1..) on a COPY of `im`.
    Returns (gridded, cell_w, cell_h). Two-tone = outline underlay + color
    overlay so it stays visible over any background (REQ-542)."""
    # labels use A-Z (single letter) — guard the config contract.
    if not (1 <= cols <= 26) or not (1 <= rows <= 99):
        raise ValueError(f"grid must be 1-26 cols x 1-99 rows, got {cols}x{rows}")
    im = im.convert("RGB").copy()
    W, H = im.size
    cw, ch = W / cols, H / rows
    d = ImageDraw.Draw(im)
    f = _font(max(12, int(cw * 0.30)))

    def line(p0, p1):
        d.line([(p0[0] - 1, p0[1] - 1), (p1[0] - 1, p1[1] - 1)], fill=outline, width=4)
        d.line([p0, p1], fill=color, width=2)

    for c in range(cols + 1):
        x = int(c * cw)
        line((x, 0), (x, H))
    for r in range(rows + 1):
        y = int(r * ch)
        line((0, y), (W, y))

    def label(x, y, t):
        d.text((x, y), t, fill=outline, font=f)
        d.text((x - 1, y - 1), t, fill=color, font=f)

    for c in range(cols):
        label(int((c + 0.5) * cw) - 8, 3, string.ascii_uppercase[c])
    for r in range(rows):
        label(4, int((r + 0.5) * ch) - 12, str(r + 1))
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
    m = re.search(r"\b([A-Z])\s*([0-9]{1,2})\b", up)
    if m:
        col = ord(m.group(1)) - 65
        row = int(m.group(2)) - 1
        if 0 <= col < cols and 0 <= row < rows:
            return {"cell": (col, row)}
    for tok in ABSTAIN_TOKENS:
        if tok in up:
            return {"abstain": tok}
    return None
