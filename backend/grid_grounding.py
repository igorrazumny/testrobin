"""REQ-542: grid-select coarse-to-fine click grounding (orchestrator).

Reasoning-first VLMs identify elements well but emit imprecise absolute pixels.
This replaces pixel emission with grid-cell SELECTION: a coarse pass locates the
region, a zoomed fine pass pins the point; the backend maps cells to pixels.

INVARIANTS (REQ-542):
  1. The model only ever returns a CELL LABEL or an abstain token — never a pixel.
  2. Exactly one image per request carries a grid; the context image has none.
  3. `locate_click_target` returns coordinates in the ORIGINAL full-resolution
     screenshot space — the SAME space the caller passes to `_to_css`. The
     internal `fit_no_resize` downscale never leaks out (no double-scaling).
  4. Color selection is deterministic given the image.
  5. Hard circuit breaker: capped at `max_model_calls`; non-convergence -> loud
     `fail`, never a guessed click.

Rendering/parsing helpers live in `grid_render`. The model HTTP call is injected
as `call_model(messages) -> str` so this is unit-testable with a stub and routes
through Platform in production.
"""
from __future__ import annotations

import io
import math
import string
from dataclasses import dataclass, field
from typing import Any, Callable

from PIL import Image, ImageDraw

from backend.grid_render import (
    b64_png, fit_no_resize, parse_answer, pick_contrasting_color, render_grid,
)

# Defaults (overridable via backend/config/settings.yaml grid_grounding:)
DEFAULTS: dict[str, Any] = {
    "coarse_cols": 12,
    "coarse_rows": 13,
    "fine_cols": 10,
    "fine_rows": 10,
    "zoom_factor": 3,
    "crop_padding_cells": 1,
    "fine_cell_stop_px": 12,      # stop zooming once a fine cell maps to <= this in ORIGINAL px
    "max_fine_passes": 2,
    # circuit breaker: total model calls per click. 6 leaves room for the
    # WRONG_REGION redo path (coarse + fine + fine-WR + re-coarse + fine) so a
    # redo can actually do a productive fine pass instead of dying at the cap.
    "max_model_calls": 6,
    "no_resize_long_edge": 1568,  # Anthropic API resizes above this
    "no_resize_megapixels": 1_150_000,
}


def _cfg(cfg: dict | None, key: str) -> Any:
    if cfg and key in cfg:
        return cfg[key]
    return DEFAULTS[key]


def _img_part(im: Image.Image) -> dict:
    return {"type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{b64_png(im)}", "detail": "high"}}


def _coarse_messages(gridded: Image.Image, cols: int, rows: int, target: str) -> list[dict]:
    last = string.ascii_uppercase[cols - 1]
    q = (f"This image is {gridded.width}x{gridded.height}px with a labeled grid "
         f"(columns A-{last} across the top, rows 1-{rows} down the left edge). "
         f"Find the target: {target}. "
         "Reply with ONLY the single grid cell whose center is on the target (e.g. 'C7'). "
         "If the target is not visible in this image, reply NOT_VISIBLE. "
         "If you cannot tell which one is the target, reply AMBIGUOUS.")
    return [{"role": "user", "content": [{"type": "text", "text": q}, _img_part(gridded)]}]


def _fine_messages(context: Image.Image, zoomed: Image.Image,
                   cols: int, rows: int, target: str) -> list[dict]:
    last = string.ascii_uppercase[cols - 1]
    q = ("TWO images. IMAGE 1 = the full page, CONTEXT ONLY, no grid; the red box marks the "
         "area enlarged in Image 2 — use it to confirm WHICH element is the target by its "
         "surrounding labels (row/column headers, nearby text). "
         f"IMAGE 2 = that area enlarged with a labeled grid (columns A-{last}, rows 1-{rows}). "
         f"Target: {target}. "
         "Using ONLY Image 2's grid, reply with ONLY the single cell whose center is on the "
         "target (e.g. 'F7'). If the target is in the wider page (Image 1) but NOT inside the "
         "Image 2 crop, reply WRONG_REGION. If the target is nowhere on the page, reply "
         "NOT_VISIBLE. If you cannot disambiguate it, reply AMBIGUOUS.")
    return [{"role": "user", "content": [
        {"type": "text", "text": q},
        {"type": "text", "text": "IMAGE 1 (context, no grid):"}, _img_part(context),
        {"type": "text", "text": "IMAGE 2 (zoom, grid):"}, _img_part(zoomed),
    ]}]


@dataclass
class GroundResult:
    """Outcome of grounding. `pixel` is in ORIGINAL full-res screenshot space."""
    pixel: tuple[int, int] | None = None
    abstain: str | None = None      # NOT_VISIBLE (caller should scroll)
    fail: str | None = None         # AMBIGUOUS / circuit-breaker / unparseable
    calls: int = 0
    trace: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        # REQ-542: a set pixel is a SUCCESS only if nothing failed/abstained
        # — guards the provisional-pixel-leak (unconverged coords as success).
        return self.pixel is not None and self.fail is None and self.abstain is None


def locate_click_target(screenshot_png: bytes, target: str,
                        call_model: Callable[[list[dict]], str],
                        cfg: dict | None = None) -> GroundResult:
    """Coarse->fine grid-select grounding. `pixel` (when set) is in ORIGINAL
    full-resolution screenshot space.

    State machine (REQ-542): coarse NOT_VISIBLE -> abstain (caller scrolls);
    coarse AMBIGUOUS/None -> fail. fine WRONG_REGION -> redo coarse ONCE (counts
    vs the cap); fine AMBIGUOUS/None/NOT_VISIBLE -> fail; cell -> pixel; if the
    fine cell still maps to > fine_cell_stop_px in ORIGINAL px and passes remain,
    zoom again. Hard circuit breaker on total model calls.
    """
    orig = Image.open(io.BytesIO(screenshot_png)).convert("RGB")
    OW, OH = orig.size  # ORIGINAL full-res — the ONLY space `pixel` is expressed in
    max_calls = _cfg(cfg, "max_model_calls")
    res = GroundResult()

    def _coarse():
        """One coarse call -> region (orig coords) (x0,y0,x1,y1), or sets res abstain/fail."""
        coarse_im, scale = fit_no_resize(orig, _cfg(cfg, "no_resize_long_edge"),
                                         _cfg(cfg, "no_resize_megapixels"))
        ccols, crows = _cfg(cfg, "coarse_cols"), _cfg(cfg, "coarse_rows")
        color, outline = pick_contrasting_color(coarse_im)
        gridded, cw, ch = render_grid(coarse_im, ccols, crows, color, outline)
        res.calls += 1
        ans = parse_answer(call_model(_coarse_messages(gridded, ccols, crows, target)), ccols, crows)
        res.trace.append(f"coarse#{res.calls}={ans}")
        if ans is None:
            res.fail = "coarse: unparseable reply"
            return None
        if "abstain" in ans:
            res.abstain = "NOT_VISIBLE" if ans["abstain"] == "NOT_VISIBLE" else None
            if res.abstain is None:
                res.fail = f"coarse: {ans['abstain']}"
            return None
        c, r = ans["cell"]
        pad = _cfg(cfg, "crop_padding_cells")
        return (max(0, int((c - pad) * cw / scale)), max(0, int((r - pad) * ch / scale)),
                min(OW, int((c + 1 + pad) * cw / scale)), min(OH, int((r + 1 + pad) * ch / scale)))

    region = _coarse()
    if region is None:
        return res

    redo_used = False
    zoom_cfg = _cfg(cfg, "zoom_factor")
    max_long = _cfg(cfg, "no_resize_long_edge")
    max_mp = _cfg(cfg, "no_resize_megapixels")
    stop_px = _cfg(cfg, "fine_cell_stop_px")
    max_fine = _cfg(cfg, "max_fine_passes")
    passes = 0
    while passes < max_fine:
        if res.calls >= max_calls:
            res.fail = f"circuit breaker: {res.calls} calls without convergence"
            return res
        x0, y0, x1, y1 = region
        crop = orig.crop((x0, y0, x1, y1))
        if crop.width == 0 or crop.height == 0:
            res.fail = "fine: empty crop region"
            return res
        # zoom UP to fill the no-resize envelope but NEVER exceed it
        # (else the API silently downscales the gridded crop and cell->pixel
        # mapping breaks). Never downscale below 1x. Use the actual factor `zf`
        # in the back-mapping.
        cw0, ch0 = crop.size
        zf = max(1.0, min(zoom_cfg, max_long / max(cw0, ch0), math.sqrt(max_mp / (cw0 * ch0))))
        zc = crop.resize((max(1, int(cw0 * zf)), max(1, int(ch0 * zf))))
        fcols, frows = _cfg(cfg, "fine_cols"), _cfg(cfg, "fine_rows")
        fcolor, foutline = pick_contrasting_color(zc)
        gz, fcw, fch = render_grid(zc, fcols, frows, fcolor, foutline)
        context, cscale = fit_no_resize(orig, max_long, max_mp)
        ctx = context.copy()
        ImageDraw.Draw(ctx).rectangle(
            (x0 * cscale, y0 * cscale, x1 * cscale, y1 * cscale), outline=(230, 0, 0), width=5)
        res.calls += 1
        passes += 1
        ans = parse_answer(call_model(_fine_messages(ctx, gz, fcols, frows, target)), fcols, frows)
        res.trace.append(f"fine#{res.calls}={ans}")
        if ans is None:
            res.fail = "fine: unparseable reply"
            return res
        if "abstain" in ans:
            tok = ans["abstain"]
            if tok == "WRONG_REGION" and not redo_used and res.calls < max_calls:
                redo_used = True
                passes -= 1  # give back the fine-pass slot this WR call consumed so
                             # the re-coarse'd region gets a productive fine pass
                region = _coarse()  # one re-coarse; bounded by redo_used + call cap
                if region is None:
                    return res
                continue
            res.abstain = "NOT_VISIBLE" if tok == "NOT_VISIBLE" else None
            res.fail = None if res.abstain else f"fine: {tok}"
            return res
        c, r = ans["cell"]
        px = int(x0 + ((c + 0.5) * fcw) / zf)
        py = int(y0 + ((r + 0.5) * fch) / zf)
        # geometric stop uses the LARGER cell dimension in ORIGINAL px.
        fine_cell_orig = max(fcw, fch) / zf
        if fine_cell_orig <= stop_px or passes >= max_fine:
            res.pixel = (px, py)   # set pixel ONLY when returning (no leak)
            return res
        half = int(fine_cell_orig * 1.5)
        region = (max(0, px - half), max(0, py - half), min(OW, px + half), min(OH, py + half))
        # do NOT set res.pixel — loop to refine (no provisional leak)

    res.fail = "fine: did not converge within max_fine_passes"
    return res
