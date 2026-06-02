"""REQ-545 Phase 1: continuous-grid mosaic CAPTURE engine (isolated).

Builds the tile mosaic the generic grounder reasons over; Phase 2 does the
grounding (continuous-grid prompt + zoom + live-verify) and routing.

Design (the architecture notes, "UI Grounding"):
  - Scrolling uses the most generic mechanism — wheel input via the injected
    `scroll` callback (the extension's `_trScrollCascade`/`_trDoCdpWheel`), so
    it works for document scroll, inner overflow containers, and eventually
    native surfaces. We never detect the scroll container.
  - Edge detection is geometry-first, AI-second: a window-scroll move
    (`method == "wheel"`) reports an exact delta, so no model call is needed;
    only when the window did NOT move (`wheel_dispatched`/`none` — an inner
    container may have scrolled, or we hit the end) do we ASK the model
    "did it scroll or reach the end?" (a pixel diff would be fooled by a
    carousel/cursor — see REQ-546 for the consensus-robustness follow-up).
  - Caps fail LOUD (no silent truncation); payload over the model's image
    limit fails loud pending the coarsen mechanism (Phase 1 gap, demo pages
    stay well under).

All I/O is injected (capture / scroll / call_model) so the engine is
unit-testable with fakes and wires to the extension + Platform in Phase 2.
"""
from __future__ import annotations

import base64
import io
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from PIL import Image

from backend.grid_render import (
    b64_png, cell_center_px, crop_fresh_strip, fit_no_resize, index_to_col_label,
    overlap_px, parse_answer, pick_contrasting_color, render_grid,
)

DEFAULTS: dict = {
    "max_v_scrolls": 20,        # fail loud past this many downward scrolls/step
    "max_h_scrolls": 10,        # fail loud past this many rightward scrolls/step
    # model per-request image budget (whole mosaic). MUST exceed the max tile
    # count from the scroll cap (1 initial + max_v_scrolls = 21) so the intended
    # SCROLL cap fails loud first, not this payload backstop. Well
    # under Anthropic's ~100-images/request ceiling.
    "max_images": 24,
    "coarse_cols": 12,          # continuous-grid columns across the page width
    "coarse_rows": 13,          # grid rows per viewport-height (sets global cell_h)
    # the column-constrained crop handed to REQ-542 is ±crop_cols_half x
    # ±crop_rows_half coarse cells around the resolved point.
    "no_resize_long_edge": 1568,
    "no_resize_megapixels": 1_150_000,
}

CaptureFn = Callable[[], Awaitable[bytes]]
ScrollFn = Callable[[str], Awaitable["ScrollOutcome"]]
ModelFn = Callable[[list[dict]], Awaitable[str]]
# REQ-548: the precise-pixel resolver — the orchestrator wires this to the proven
# REQ-542 grid_grounding.locate_click_target (run in a thread). Takes a
# COLUMN-CONSTRAINED crop + the target, returns (x,y) in CROP space, or None.
RefineFn = Callable[[bytes, str], Awaitable["tuple[int, int] | None"]]


def _cfg(cfg: dict | None, key: str):
    return cfg[key] if cfg and key in cfg else DEFAULTS[key]


# Extension scroll methods (REQ-475 cascade) where the WINDOW moved by a
# measurable delta — geometry is reliable, no AI edge-check needed. The rest
# (container / wheel_dispatched / none) left the window static: an inner
# container may have scrolled or we hit the end, so the model must decide.
WINDOW_SCROLL_METHODS = frozenset({"window", "window-snap", "wheel"})


@dataclass
class ScrollOutcome:
    """Normalized result of one scroll (Phase 2b maps the extension's
    `scroll_result` onto this via `scroll_outcome_from_result`). `method`
    mirrors the extension cascade; a window-moving method carries an exact
    (dx,dy); container/wheel_dispatched/none left the window static."""
    method: str = "wheel"
    dx: int = 0
    dy: int = 0
    scroll_y: int | None = None   # absolute window.scrollY after the scroll (if known)

    @property
    def window_moved(self) -> bool:
        return self.method in WINDOW_SCROLL_METHODS


def scroll_outcome_from_result(result: dict | None) -> ScrollOutcome:
    """Map the extension's `scroll_result` payload (REQ-475 cascade) onto a
    ScrollOutcome. `None`/empty (timeout / no-progress) -> method 'none'
    (window static -> the loop asks the model). Window-moving methods carry the
    exact deltaX/deltaY; container/wheel_dispatched are window-static.

    Shape-robust: `_wait_for_message` returns the UNWRAPPED data dict (it has
    'method' directly), but a caller may also pass the full {'data': {...}}
    envelope — accept either."""
    d = result or {}
    if "method" not in d and isinstance(d.get("data"), dict):
        d = d["data"]
    data = d or {}
    method = data.get("method") or "none"
    try:
        dx = int(data.get("deltaX", 0) or 0)
        dy = int(data.get("deltaY", 0) or 0)
    except (TypeError, ValueError):
        dx = dy = 0
    sy = data.get("scrollY")
    try:
        scroll_y = int(sy) if sy is not None else None
    except (TypeError, ValueError):
        scroll_y = None
    return ScrollOutcome(method=method, dx=dx, dy=dy, scroll_y=scroll_y)


@dataclass
class Tile:
    """A captured (overlap-cropped) tile and its PAGE-space offset. Phase 2
    overlays the continuous grid using these offsets + a global cell size."""
    png: bytes
    page_x: int
    page_y: int
    width: int
    height: int


@dataclass
class Mosaic:
    tiles: list[Tile] = field(default_factory=list)
    fail: str | None = None
    trace: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.fail is None and bool(self.tiles)


def edge_messages(prev_png: bytes, new_png: bytes, axis: str) -> list[dict]:
    """Structured edge-check prompt. Returns a yes/no on whether the scroll
    revealed new content or hit the end — robust to looping animations."""
    move = "downward" if axis == "y" else "rightward"

    def part(b: bytes) -> dict:
        return {"type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{base64.b64encode(b).decode()}",
                              "detail": "high"}}

    q = ("Two screenshots of the SAME UI: BEFORE and AFTER a "
         f"{move} scroll attempt. Did the content actually scroll to reveal NEW "
         "material, or did we reach the end (the frames show the same content, "
         "ignoring any looping animation / video / blinking cursor)? "
         'Reply with ONLY JSON: {"reached_end": true} or {"reached_end": false}.')
    return [{"role": "user", "content": [
        {"type": "text", "text": q},
        {"type": "text", "text": "BEFORE:"}, part(prev_png),
        {"type": "text", "text": "AFTER:"}, part(new_png),
    ]}]


def parse_edge_answer(text: str) -> bool | None:
    """Parse an edge-check reply into reached_end (bool), or None if junk.
    Tolerant of JSON, chatty prose, and bare yes/no."""
    if not text:
        return None
    m = re.search(r'"?reached_end"?\s*[:=]\s*(true|false)', text, re.I)
    if m:
        return m.group(1).lower() == "true"
    low = text.strip().lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    # NO loose phrase-matching — a chatty/ambiguous reply returns None
    # so the caller fails loud rather than risking a false-positive "end" that
    # silently truncates the mosaic. The prompt mandates JSON; REQ-546 hardens it.
    return None


async def _ai_reached_end(call_model: ModelFn, prev: bytes, new: bytes,
                          axis: str, trace: list[str]) -> bool | None:
    raw = await call_model(edge_messages(prev, new, axis))
    val = parse_edge_answer(raw)
    trace.append(f"{axis}: edge-check {raw!r} -> {val}")
    if val is None:
        # No silent truncation (REQ-545 mandate): an unparseable
        # edge answer must NOT be guessed as "end" — that could drop un-captured
        # content holding the target. Signal a loud failure to the caller (None);
        # REQ-546's light-model consensus hardens this so a genuine page doesn't
        # trip on a rare parse miss.
        trace.append(f"{axis}: edge-check UNPARSEABLE -> fail loud (no truncation)")
        return None
    return val


async def capture_strip(capture: CaptureFn, scroll: ScrollFn, call_model: ModelFn,
                        axis: str, cfg: dict | None = None) -> tuple[list[Tile], str | None, list[str]]:
    """Capture a 1-D tile strip along `axis` ('y'=down, 'x'=right). tiles[0] is
    the current viewport; each later tile is the fresh (overlap-cropped) strip a
    scroll revealed. Returns (tiles, fail, trace). fail is set (loud) if the
    scroll cap is hit while content is still scrolling."""
    if axis not in ("x", "y"):
        raise ValueError(f"axis must be 'x' or 'y', got {axis!r}")
    direction = "down" if axis == "y" else "right"
    max_scrolls = _cfg(cfg, "max_v_scrolls" if axis == "y" else "max_h_scrolls")
    trace: list[str] = []

    first = await capture()
    im0 = Image.open(io.BytesIO(first))
    vw, vh = im0.size
    viewport = vh if axis == "y" else vw
    tiles = [Tile(png=first, page_x=0, page_y=0, width=vw, height=vh)]
    cum = 0   # cumulative scroll BEFORE the current iteration (page-space, S_{n-1})

    for n in range(max_scrolls):
        prev = tiles[-1].png
        out = await scroll(direction)
        new_png = await capture()
        moved = abs(out.dy if axis == "y" else out.dx)
        if out.window_moved and moved > 0:
            delta = moved                       # exact window-scroll geometry
        else:
            # Window static. REQ-548 #6 short-circuit: at the very top with
            # nothing to scroll (scroll_y == 0 on the first probe), the page fits
            # the viewport -> single-tile mosaic, no AI edge-check needed.
            if n == 0 and out.scroll_y == 0:
                trace.append(f"{axis}: single viewport (scroll_y==0, window static)")
                return tiles, None, trace
            # Otherwise ask the model whether we reached the end.
            ended = await _ai_reached_end(call_model, prev, new_png, axis, trace)
            if ended is None:                    # unparseable -> fail loud
                return tiles, (f"{axis}-axis edge check unparseable — fail loud "
                               "(no silent mosaic truncation; REQ-546 hardens it)"), trace
            if ended:
                trace.append(f"{axis}: end at scroll {n + 1}")
                return tiles, None, trace
            # REQ-548 #3: window static but the model says content scrolled = an
            # inner-container / native scroll whose delta we CANNOT measure.
            # Do NOT fake `delta = nominal` (that built a corrupted mosaic and
            # crashed later). Fail loud — this layout is the documented Phase-2
            # deferred case.
            return tiles, (f"{axis}-axis: content scrolled but the window did not move "
                           "(inner-container/native scroll) — unmeasurable, fail loud "
                           "(deferred to the 2D/inner-scroll phase)"), trace
        ov = overlap_px(viewport, delta)
        strip = crop_fresh_strip(Image.open(io.BytesIO(new_png)), ov, axis)
        # the fresh strip (top `overlap` px cropped off) starts at the
        # PREVIOUS viewport's bottom = cum + viewport, NOT the cumulative scroll
        # `cum + delta`. Using the scroll offset corrupted the continuous row
        # numbering (tiles overlapping by `overlap` -> duplicate row labels).
        top = cum + viewport
        cum += delta
        buf = io.BytesIO()
        strip.convert("RGB").save(buf, format="PNG")
        px, py = (0, top) if axis == "y" else (top, 0)
        tiles.append(Tile(png=buf.getvalue(), page_x=px, page_y=py,
                          width=strip.width, height=strip.height))
        trace.append(f"{axis}: tile {len(tiles)} top={top} delta={delta} "
                     f"method={out.method}")
    # cap exhausted without reaching the end -> fail loud (never truncate silently)
    return tiles, (f"{axis}-axis scroll cap ({max_scrolls}) hit before the end "
                   "(content still scrolling) — fail loud"), trace


async def build_mosaic(capture: CaptureFn, scroll: ScrollFn, call_model: ModelFn,
                       cfg: dict | None = None) -> Mosaic:
    """Build the page mosaic. Phase 1 captures the VERTICAL strip (the common +
    demo case: headers scroll off the top). 2-D horizontal composition reuses
    `capture_strip(axis='x')` and is the next increment (documented loudly; the
    near-term targets are document-scroll vertical)."""
    tiles, fail, trace = await capture_strip(capture, scroll, call_model, "y", cfg)
    m = Mosaic(tiles=tiles, fail=fail, trace=trace)
    if fail:
        return m
    # derive the budget so it ALWAYS exceeds the scroll-cap tile count
    # (1 + max_v_scrolls), keeping the SCROLL cap the first-firing bound even if
    # max_v_scrolls is later raised.
    max_images = max(_cfg(cfg, "max_images"), _cfg(cfg, "max_v_scrolls") + 4)
    if len(m.tiles) > max_images:
        # Never silently drop tiles. Coarsening (REQ-545: merge+downscale groups
        # to fit the image budget) is a Phase-1 gap — fail loud until built.
        m.fail = (f"mosaic has {len(m.tiles)} tiles > max_images {max_images}; "
                  "coarsening not yet implemented — fail loud (no tile dropped)")
    return m


# ── Phase 2a: grounding over the mosaic (coarse page location) ───────────────
# The L1 pass finds WHICH global cell holds the target -> a PAGE-space pixel.
# Phase 2b scrolls that into the live viewport and re-grounds with the proven
# REQ-542 grid_grounding for the exact pixel (that IS the live-verify pass), so
# there is no separate L2 zoom here.

@dataclass
class GenericGroundResult:
    """Coarse grounding outcome. `page_pixel` is in PAGE space (top-left of the
    full scrollable page = origin) — Phase 2b scrolls it into view to act."""
    page_pixel: tuple[int, int] | None = None
    tile_index: int | None = None  # which tile holds the target (for reposition)
    abstain: str | None = None     # NOT_VISIBLE (nowhere in the mosaic)
    fail: str | None = None        # AMBIGUOUS / unparseable / empty
    calls: int = 0
    trace: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.page_pixel is not None and self.fail is None and self.abstain is None


def _mosaic_messages(parts: list[tuple], ccols: int, total_rows: int, target: str) -> list[dict]:
    last = index_to_col_label(ccols - 1)
    q = (f"These {len(parts)} images are TOP-TO-BOTTOM slices of ONE web page that "
         f"share a SINGLE continuous grid: columns A-{last} left-to-right, rows "
         f"numbered 1-{total_rows} continuously DOWN the whole page. A slice's row "
         "numbers CONTINUE from the slice above — they do NOT restart per image. "
         f"Find the target: {target}. Reply with ONLY the single global cell whose "
         "center is on the target (e.g. 'C11'). If the target is in none of the "
         "slices, reply NOT_VISIBLE. If you cannot tell which cell, reply AMBIGUOUS.")
    content: list[dict] = [{"type": "text", "text": q}]
    for i, (img, rs, re_) in enumerate(parts):
        content.append({"type": "text", "text": f"SLICE {i + 1} (rows {rs + 1}-{re_}):"})
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64_png(img)}",
                                      "detail": "high"}})
    return [{"role": "user", "content": content}]


async def locate_in_mosaic(mosaic: Mosaic, target: str, call_model: ModelFn,
                           cfg: dict | None = None) -> GenericGroundResult:
    """L1: render the continuous grid across the mosaic's tiles, ask the model
    for the single GLOBAL cell on the target, and map it to a PAGE-space pixel.
    One model call; precision comes from the Phase-2b live re-grounding."""
    res = GenericGroundResult(trace=list(mosaic.trace))
    if not mosaic.tiles:
        res.fail = "empty mosaic"
        return res
    t0 = mosaic.tiles[0]
    ccols, crows = _cfg(cfg, "coarse_cols"), _cfg(cfg, "coarse_rows")
    cell_w = t0.width / ccols          # global cell size (page space, from viewport)
    cell_h = t0.height / crows
    max_long, max_mp = _cfg(cfg, "no_resize_long_edge"), _cfg(cfg, "no_resize_megapixels")

    parts: list[tuple] = []
    total_rows = 0
    for t in mosaic.tiles:
        im = Image.open(io.BytesIO(t.png)).convert("RGB")
        im, _ = fit_no_resize(im, max_long, max_mp)   # keep tiles API-sharp
        row_start = round(t.page_y / cell_h)
        rows = max(1, round(t.height / cell_h))
        color, outline = pick_contrasting_color(im)
        gridded, _, _ = render_grid(im, ccols, rows, color, outline,
                                    col_start=0, row_start=row_start)
        parts.append((gridded, row_start, row_start + rows))
        total_rows = max(total_rows, row_start + rows)

    res.calls += 1
    reply = await call_model(_mosaic_messages(parts, ccols, total_rows, target))
    ans = parse_answer(reply, ccols, total_rows)
    res.trace.append(f"mosaic L1 reply={reply!r} -> {ans}")
    if ans is None:
        res.fail = "mosaic: unparseable reply"
        return res
    if "abstain" in ans:
        res.abstain = "NOT_VISIBLE" if ans["abstain"] == "NOT_VISIBLE" else None
        if res.abstain is None:
            res.fail = f"mosaic: {ans['abstain']}"
        return res
    c, r = ans["cell"]
    x, y = cell_center_px(c, r, cell_w, cell_h)   # global cell -> PAGE-space pixel
    res.page_pixel = (int(x), int(y))
    res.tile_index = next((i for i, (_, rs, re_) in enumerate(parts) if rs <= r < re_),
                          len(parts) - 1)
    res.trace.append(f"mosaic cell=({c},{r}) tile={res.tile_index} "
                     f"-> page=({int(x)},{int(y)})")
    return res


# ── reposition + end-to-end ground_target ───────────────────────────────────
# (REQ-548: refine_in_frame retired — the precise pixel is resolved by the
#  injected RefineFn, which the orchestrator wires to the proven REQ-542
#  grid_grounding.locate_click_target. The generic path no longer reimplements
#  the fine-grounding state machine.)


@dataclass
class GroundedClick:
    """Final outcome of ground_target. `pixel` is in the FRESH FRAME's screenshot
    space (same space the orchestrator's _to_css expects). `frame_png` is that
    frame (for the marker + evidence)."""
    pixel: tuple[int, int] | None = None
    frame_png: bytes | None = None
    abstain: str | None = None
    fail: str | None = None
    calls: int = 0
    trace: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.pixel is not None and self.fail is None and self.abstain is None


async def _scroll_to_top(scroll: ScrollFn, cfg: dict | None) -> None:
    # prefer the authoritative signal — window.scrollY == 0 means
    # definitively at the document top. Fall back to "window didn't move" when
    # scrollY is unknown (the window-static fallback can be fooled by an inner
    # container, the deferred case).
    for _ in range(_cfg(cfg, "max_v_scrolls")):
        out = await scroll("up")
        if out.scroll_y == 0:
            break
        if not out.window_moved:
            break


async def _reposition(scroll: ScrollFn, target_y: int, viewport_h: int,
                      cfg: dict | None) -> tuple[int, bool]:
    """Scroll the target page-Y into the live viewport (replay-to-tile via
    window-scroll accumulation). Returns (scroll_offset, reached). reached is
    True iff the target ended up inside the viewport; reached=False means the
    window could not scroll far enough — document end, or an inner-container /
    native scroll we don't yet drive — so the caller FAILS LOUD
    instead of refining a mispositioned frame."""
    await _scroll_to_top(scroll, cfg)
    acc = 0
    comfort = int(viewport_h * 0.9)   # pull the target up to within ~90% of the view
    for _ in range(_cfg(cfg, "max_v_scrolls")):
        if target_y <= acc + comfort:
            break
        out = await scroll("down")
        if not out.window_moved:
            break                                     # window can't scroll further
        acc += abs(out.dy)
    reached = acc <= target_y < acc + viewport_h
    return acc, reached


async def ground_target(capture: CaptureFn, scroll: ScrollFn, call_model: ModelFn,
                        refine: "RefineFn", target: str,
                        cfg: dict | None = None) -> GroundedClick:
    """End-to-end generic grounding (REQ-545/548): scroll to top -> build the
    mosaic -> locate the global cell (column from header context) -> reposition
    the target into the live viewport -> hand a COLUMN-CONSTRAINED crop of the
    fresh frame to the injected `refine` (the PROVEN REQ-542 grounder) for the
    exact pixel. `refine(crop_png, target) -> (x,y) in CROP space or None`.
    REQ-548: the generic path solves the GLOBAL-context problem; REQ-542 solves
    the precise-pixel problem (its circuit breaker / WRONG_REGION redo /
    convergence) — we do NOT reimplement it. Returns the pixel in FRAME space."""
    res = GroundedClick()
    await _scroll_to_top(scroll, cfg)
    mosaic = await build_mosaic(capture, scroll, call_model, cfg)
    res.trace += mosaic.trace
    if not mosaic.ok:
        res.fail = mosaic.fail or "mosaic build failed"
        return res
    loc = await locate_in_mosaic(mosaic, target, call_model, cfg)
    res.trace += loc.trace
    res.calls += loc.calls
    if loc.abstain:
        res.abstain = loc.abstain
        return res
    if not loc.ok:
        res.fail = loc.fail or "mosaic locate failed"
        return res
    page_x, page_y = loc.page_pixel
    viewport_h = mosaic.tiles[0].height
    scroll_y, reached = await _reposition(scroll, page_y, viewport_h, cfg)
    if not reached:
        res.fail = ("could not scroll the target into the viewport (window scroll "
                    "exhausted — likely an inner-container/native scroll, deferred "
                    "to the 2D phase)")
        res.trace.append(f"reposition scroll_y={scroll_y} target_y={page_y} NOT reached")
        return res
    frame = await capture()
    res.frame_png = frame
    vx, vy = page_x, page_y - scroll_y
    res.trace.append(f"reposition scroll_y={scroll_y} -> coarse viewport=({vx},{vy})")
    # Column-constrained crop around the coarse point (narrow in x = the column
    # constraint, so REQ-542 can't re-decide the column; taller in y for context),
    # then hand it to the proven grounder for the precise pixel (REQ-548).
    im = Image.open(io.BytesIO(frame)).convert("RGB")
    W, H = im.size
    cw = W / _cfg(cfg, "coarse_cols")
    ch = H / _cfg(cfg, "coarse_rows")
    hw, hh = cw * 1.5, ch * 3
    cx0, cy0 = max(0, int(vx - hw)), max(0, int(vy - hh))
    cx1, cy1 = min(W, int(vx + hw)), min(H, int(vy + hh))
    crop = im.crop((cx0, cy0, cx1, cy1))
    if crop.width < 2 or crop.height < 2:
        res.fail = "refine: empty crop region"
        return res
    buf = io.BytesIO()
    crop.save(buf, format="PNG")
    res.calls += 1
    cell = await refine(buf.getvalue(), target)   # (x,y) in CROP space via REQ-542
    if cell is None:
        res.fail = "refine: REQ-542 grounder did not resolve a pixel in the crop"
        return res
    # bounds-check the crop-space pixel before mapping to the frame, so
    # a bogus coordinate can't translate into an off-target frame pixel.
    if not (0 <= cell[0] < crop.width and 0 <= cell[1] < crop.height):
        res.fail = f"refine: pixel {tuple(cell)} out of crop bounds {crop.width}x{crop.height}"
        return res
    res.pixel = (cx0 + int(cell[0]), cy0 + int(cell[1]))   # crop -> frame
    res.trace.append(f"refine(REQ-542) crop=({cx0},{cy0},{cx1},{cy1}) cell={cell} -> pixel={res.pixel}")
    return res
