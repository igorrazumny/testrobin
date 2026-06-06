"""REQ-549: AI-driven incremental continuous-grid grounder.

Replaces REQ-545/548's MECHANICAL build (scroll-to-top + tile-the-whole-document
+ page_y reposition), which over-scrolled visible targets and broke modals (it
scrolled the BACKGROUND behind a fixed overlay). This grounder works like a human
searching a page:

  - Start from the CURRENT view (no reflexive scroll-to-top). The single
    screenshot is just the 1-tile sub-case.
  - AI-driven loop: each turn the model looks at the accumulated tiles (rendered
    with ONE continuous grid) and returns exactly one of CELL / SCROLL_UP /
    SCROLL_DOWN / NOT_VISIBLE / AMBIGUOUS, plus an `overlay` flag. CELL -> ground;
    SCROLL_* -> scroll, capture, store the new tile, re-ask.
  - Tiles are stored in a dict keyed by ABSOLUTE window.scrollY (carried on every
    screenshot_result). This auto-dedupes yo-yo scrolls and decouples the live
    view from any list index. Each tile is a FULL viewport screenshot: because the
    grid is anchored to absolute document-Y, an overlapping row carries the SAME
    label in every tile that shows it, so there is no strip-crop / seam math.
  - Continuous row labels are anchored to absolute scrollY via FLOOR + a sub-cell
    pixel offset (NOT round() — a ~half-cell skew could push the column-constrained
    crop into the adjacent row, which the REQ-542 refine pass can't recover from).
  - Modal/overlay VISION GUARD: when the model flags an overlay, page scrolling is
    SUPPRESSED (the extension cascade tries window-scroll first, which is exactly
    what scrolled the background behind the modal); we ground in the current view.
    A target below a modal's own fold fails loud (internal-modal scroll needs an
    extension cascade-variant, deferred).
  - Precise pixel via the PROVEN REQ-542 grounder (injected `refine`) on a
    column-constrained crop — not reimplemented here (REQ-548).

All I/O is injected (capture / scroll / call_model / refine) so the engine is
unit-testable with fakes and wires to the extension + Platform in the orchestrator.

CONTRACT CHANGE (REQ-549): `capture()` now returns (png_bytes, scroll_y|None) —
the absolute window.scrollY of the captured frame (from screenshot_result). The
orchestrator's `_generic_capture` surfaces it.
"""
from __future__ import annotations

import io
import json
import math
import re
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from PIL import Image

from backend.grid_render import (
    b64_png, col_label_to_index, compose_gutters, content_bbox, dark_ratio, fit_no_resize,
    index_to_col_label, parse_refine_cell, parse_skip_cell, pick_contrasting_color, render_grid,
    render_refine_grid, render_skip_zoom_grid, refine_cell_to_crop_px, skip_cell_to_crop_px,
)

DEFAULTS: dict = {
    "max_nav": 8,               # navigation turns (scrolls) before fail loud
    "coarse_cols": 12,          # continuous-grid columns across the viewport width
    "coarse_rows": 13,          # grid rows per viewport height (sets the global cell_h)
    "dedup_epsilon_px": 8,      # two captures within this scrollY = the same tile
    "max_parse_retries": 2,     # re-ask the model this many times when a reply won't parse
    # (no max_images: max_nav+1 bounds the tile/image count directly — REQ-549)
    "no_resize_long_edge": 1568,
    "no_resize_megapixels": 1_150_000,
    # REQ-552 Level-2 grid zoom: crop a ±zoom_cells_half-cell neighborhood around the
    # located Level-1 cell (tolerates a ±1-cell Level-1 error + gives context), overlay the
    # SKIP-NUMBERED fine grid (fine_per_coarse below), ask the SAME model for the precise
    # cell. NEVER pixels — the model only names grid cells; we click the fine cell's center.
    "zoom_cells_half": 1.5,
    # REQ-556 (agent-located-cell refine, _refine_at_cell): a TIGHTER, ASYMMETRIC crop than the
    # legacy zoom_cells_half. The agent already located the cell, so the refine doesn't need a wide
    # ±1.5-cell search window — that just gives the model ~12x12 fine cells to miscount (the step-3
    # "Clear form" sub-row mispick). Vertically tight (target row dominates → sub-row unambiguous);
    # horizontally a bit wider (a target can straddle a neighbor column, e.g. "Clear form" over I/J).
    "refine_cells_half_x": 1.0,
    "refine_cells_half_y": 0.65,
    # REQ-552: each coarse Level-1 cell owns this many fine sub-cells per axis in
    # the zoom (cell_w/cell_h ≈ 171px coarse → ~43px fine ≈ a matrix checkbox).
    # Must be <= 9 (the sub-digit stays under the tens place of the skip label).
    "fine_per_coarse": 4,
}

# Capture returns (png, absolute scrollY|None). Scroll takes a direction and returns
# a ScrollOutcome. call_model takes chat messages -> text (used for BOTH the Level-1 nav
# decision and the Level-2 grid zoom — mechanic 8, no pixel refiner anymore).
CaptureFn = Callable[[], Awaitable["tuple[bytes, int | None]"]]
ScrollFn = Callable[[str], Awaitable["ScrollOutcome"]]
ModelFn = Callable[[list[dict]], Awaitable[str]]


def _cfg(cfg: dict | None, key: str):
    return cfg[key] if cfg and key in cfg else DEFAULTS[key]


# Extension scroll methods (REQ-475 cascade) where the WINDOW moved by a measurable
# delta. The rest (container / wheel_dispatched / none) left the window static.
WINDOW_SCROLL_METHODS = frozenset({"window", "window-snap", "wheel"})


@dataclass
class ScrollOutcome:
    """Normalized result of one scroll (the orchestrator maps the extension's
    `scroll_result` onto this via `scroll_outcome_from_result`)."""
    method: str = "wheel"
    dx: int = 0
    dy: int = 0
    scroll_y: int | None = None   # absolute window.scrollY after the scroll (if known)

    @property
    def window_moved(self) -> bool:
        return self.method in WINDOW_SCROLL_METHODS


def scroll_outcome_from_result(result: dict | None) -> ScrollOutcome:
    """Map the extension's `scroll_result` payload onto a ScrollOutcome. `None`/empty
    (timeout / no-progress) -> method 'none'. Shape-robust: accepts the unwrapped data
    dict (has 'method' directly) or the full {'data': {...}} envelope."""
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


def coerce_scroll_y(value) -> int | None:
    """Coerce a raw scrollY (from the extension's screenshot_result) to int, or None if
    absent/malformed. The extension sends Math.round(window.scrollY) — normally already
    an int — but this is the defensive coercion the orchestrator applies before handing
    it to the grounder. Pure + testable here (the orchestrator module isn't
    collectable in CI, so the parsing logic lives where it can be unit-tested)."""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def scroll_y_from_capture(payload: dict | None) -> int | None:
    """Extract absolute scrollY from a screenshot_result payload. CONTRACT (content.js
    + background.js): the message is {type:"screenshot_result", data:{screenshot,
    viewport:{...,scrollY}}}, and `_wait_for_message` returns the unwrapped `data` dict
    — so scrollY lives at payload['viewport']['scrollY'], NOT top-level (live-retest bug
    2026-06-04: reading payload['scrollY'] gave None on every frame → the first-capture
    anchor fail-loud aborted step 3). NOTE scroll_result nests scrollY DIFFERENTLY (at
    data.scrollY top-level), which is why scrolling worked but capture didn't. Defensive
    top-level fallback kept for robustness."""
    d = payload or {}
    vp = d.get("viewport")
    if isinstance(vp, dict) and vp.get("scrollY") is not None:
        return coerce_scroll_y(vp.get("scrollY"))
    return coerce_scroll_y(d.get("scrollY"))      # defensive top-level fallback


def scroll_x_from_capture(payload: dict | None) -> int:
    """REQ-554: absolute scrollX from a screenshot_result payload (viewport.scrollX),
    mirror of scroll_y_from_capture. Returns 0 when absent — most pages do not scroll
    horizontally, and 0 is the correct anchor for a full-width capture (so the columns
    line up with no x-offset). Never None: a missing scrollX is unambiguously 0, unlike
    scrollY whose first-frame None must fail loud to anchor the vertical grid."""
    d = payload or {}
    vp = d.get("viewport")
    raw = vp.get("scrollX") if isinstance(vp, dict) else None
    if raw is None:
        raw = d.get("scrollX")
    if raw is None:
        return 0                                  # genuinely absent -> 0 (no horizontal scroll)
    val = coerce_scroll_y(raw)                     # reuse the tolerant int coercion
    if val is None:                               # present but unparseable garbage -> fail loud
        raise ValueError(f"unparseable scrollX in capture payload: {raw!r}")
    return val


@dataclass
class Tile:
    """A FULL viewport screenshot and the ABSOLUTE window.scrollY of its top. The
    continuous grid is anchored to absolute document-Y, so tiles need no overlap
    crop — an overlapping row gets the same label in every tile that shows it."""
    png: bytes
    scroll_y: int
    width: int
    height: int


@dataclass
class GroundedClick:
    """Final outcome. `pixel` is in the FRESH FRAME's screenshot space (the space
    the orchestrator's _to_css expects). `frame_png` is that frame (marker/evidence)."""
    pixel: tuple[int, int] | None = None
    frame_png: bytes | None = None
    abstain: str | None = None
    fail: str | None = None
    calls: int = 0
    trace: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.pixel is not None and self.fail is None and self.abstain is None


# ── navigation decision (the model's per-turn answer) ────────────────────────

_NAV_ACTIONS = ("CELL", "SCROLL_UP", "SCROLL_DOWN", "NOT_VISIBLE", "AMBIGUOUS")


@dataclass
class NavDecision:
    overlay: bool = False
    action: str = ""
    cell: tuple[int, int] | None = None   # (col_idx 0-based, global_row 1-based)


def _nav_messages(parts: list[tuple], ccols: int, row_lo: int, row_hi: int,
                  target: str) -> list[dict]:
    """Build the per-turn navigation prompt over the accumulated tiles. `parts` is a
    list of (gridded_png, top_row_label, bottom_row_label) ordered TOP-TO-BOTTOM."""
    last_col = index_to_col_label(ccols - 1)
    q = (
        f"These {len(parts)} image(s) are slices of ONE web page, ordered TOP-TO-BOTTOM. "
        f"They share ONE continuous grid: columns A-{last_col} left-to-right, and rows "
        f"numbered continuously DOWN the whole page (currently rows {row_lo}-{row_hi} are "
        "shown). A row number means the SAME physical row in every slice — slices may "
        "OVERLAP, and an overlapping row shows the SAME number in both. Use the grid to "
        "correlate a column HEADER in one slice with a cell in another by SHARED COLUMN.\n\n"
        f"TARGET to locate: {target}\n\n"
        "First decide: is a modal / dialog / popup / cookie-or-consent OVERLAY currently "
        "BLOCKING the page? Then choose ONE action:\n"
        "  - CELL: you can SEE the target now -> give the single global cell whose CENTER "
        "is on it, e.g. \"C11\".\n"
        "  - SCROLL_UP: the target (or the column header you need to identify it) is ABOVE "
        "what is shown.\n"
        "  - SCROLL_DOWN: the target is BELOW what is shown.\n"
        "  - NOT_VISIBLE: the target is not on this page at all.\n"
        "  - AMBIGUOUS: you can see it but cannot determine the exact cell.\n"
        "If an overlay IS active, ground the target WITHIN the overlay using CELL and do "
        "NOT request scrolling (scrolling would move the page behind the modal).\n\n"
        'Reply with ONLY JSON: {"overlay": true|false, "action": "CELL"|"SCROLL_UP"|'
        '"SCROLL_DOWN"|"NOT_VISIBLE"|"AMBIGUOUS", "cell": "C11"}. Omit "cell" unless '
        "action is CELL."
    )
    content: list[dict] = [{"type": "text", "text": q}]
    for i, (img, lo, hi) in enumerate(parts):
        content.append({"type": "text", "text": f"SLICE {i + 1} (rows {lo}-{hi}):"})
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64_png(img)}",
                                      "detail": "high"}})
    return [{"role": "user", "content": content}]


def _extract_json(text: str) -> dict | None:
    """Pull the model's JSON object out of the reply (the prompt mandates JSON).
    Tries the whole string, then each minimal/greedy {...} block. A chatty
    model may emit an EXAMPLE dict before its real answer (e.g. 'the format is
    {"example":"C5"} ... my decision: {"action":"CELL","cell":"C5"}'), so don't just
    take the first match — collect all valid dicts, PREFER one carrying an "action"
    key (the decision), and among those take the LAST (the final answer)."""
    candidates = [text]
    candidates += re.findall(r"\{.*?\}", text, re.S)   # minimal objects, in order
    candidates += re.findall(r"\{.*\}", text, re.S)    # greedy (nested / whole)
    valid: list[dict] = []
    for c in candidates:
        try:
            v = json.loads(c)
        except Exception:
            continue
        if isinstance(v, dict):
            valid.append(v)
    if not valid:
        return None
    with_action = [v for v in valid if any(str(k).lower() == "action" for k in v)]
    return with_action[-1] if with_action else valid[-1]


def _as_bool(v) -> bool:
    """Truthiness that handles LLM stringly-typed JSON: the string "false" is FALSE,
    not Python-truthy (bool("false") is True, which would falsely arm the
    overlay guard and suppress legitimate scrolls)."""
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("true", "1", "yes")


def _parse_cell(s: str, ccols: int, row_lo: int, row_hi: int) -> tuple[int, int] | None:
    """A "C11"-style token -> (col_idx 0-based, global_row 1-based), validated against
    the shown grid. None if absent or out of range."""
    m = re.search(r"\b([A-Z]{1,3})\s*([0-9]{1,4})\b", s.upper())
    if not m:
        return None
    try:
        col = col_label_to_index(m.group(1))           # reuse grid_render (A=0, Z=25, AA=26)
    except ValueError:
        return None
    grow = int(m.group(2))
    if 0 <= col < ccols and row_lo <= grow <= row_hi:
        return (col, grow)
    return None


def parse_grid_cell(s: str | None, ccols: int) -> tuple[int, int] | None:
    """REQ-555: parse the cell the AGENT names on its accumulated mosaic continuous grid —
    a column-letter + global-row token like "H15" -> (col_idx 0-based, global_row 1-based).
    Unlike `_parse_cell` there is NO row_lo/row_hi window: the agent may name any global row
    it saw ACROSS the mosaic (a row that is not in the single current frame), so we validate
    only col in [0, ccols) and row >= 1 and let the reposition fail loud if the row is bogus.
    None on junk/out-of-range (caller falls back to the legacy navigation path)."""
    if not s:
        return None
    matches = re.findall(r"\b([A-Z]{1,3})\s*([0-9]{1,4})\b", str(s).upper())
    if not matches:
        return None
    # Collect every in-range cell-like token. "First match wins" is a classic LLM
    # failure mode — a chatty `cell="see A1, click H15"` would otherwise ground the WRONG token.
    # Require exactly ONE distinct in-range cell; multiple distinct tokens are AMBIGUOUS -> None
    # so the caller re-asks rather than guessing. (A single answer repeated is still one.)
    cells = set()
    for col_s, row_s in matches:
        try:
            col = col_label_to_index(col_s)
        except ValueError:
            continue
        grow = int(row_s)
        if 0 <= col < ccols and grow >= 1:
            cells.add((col, grow))
    return next(iter(cells)) if len(cells) == 1 else None


def parse_nav(text: str, ccols: int, row_lo: int, row_hi: int) -> NavDecision | None:
    """Parse the model's nav reply into a NavDecision, or None for junk.

    JSON-FIRST: the prompt mandates a JSON object, so we json.loads it and
    read overlay/action/cell as STRUCTURED fields. Only when there is no JSON at all
    do we fall back to scanning prose — and even then a concrete in-range CELL wins
    over a bare scroll token, so chain-of-thought like "I considered SCROLL_DOWN but
    chose C5" grounds C5 instead of scrolling. A CELL action with no valid cell
    degrades to AMBIGUOUS (fail loud upstream)."""
    if not text:
        return None
    data = _extract_json(text)
    up = text.strip().upper()

    if data is not None:
        overlay = _as_bool(data.get("overlay"))      # "false" string -> False
        action = str(data.get("action") or "").strip().upper()
        if action not in _NAV_ACTIONS:
            action = ""
        cell_str = str(data.get("cell") or "")
        cell = _parse_cell(cell_str, ccols, row_lo, row_hi) if cell_str else None
        if not action:
            action = "CELL" if cell else ""
        if not action:
            return None
    else:
        # No JSON — prose fallback. Cell first (a concrete answer beats a scroll
        # mention buried in reasoning), then bare action tokens.
        # A chatty reply won't say OVERLAY:TRUE, so also treat natural-
        # language overlay words as an overlay. Over-triggering is the SAFE
        # direction — it suppresses a page scroll (the background-scroll bug) rather
        # than risking it; the worst case is grounding the current view / fail-loud.
        overlay = bool(re.search(r'"?OVERLAY"?\s*[:=]\s*TRUE', up)
                       or re.search(r"\b(OVERLAY|MODAL|DIALOG|POPUP)\b", up))
        cell = _parse_cell(up, ccols, row_lo, row_hi)
        if cell:
            action = "CELL"
        else:
            action = ""
            for tok in ("NOT_VISIBLE", "AMBIGUOUS", "SCROLL_UP", "SCROLL_DOWN", "CELL"):
                if re.search(rf"\b{tok}\b", up):
                    action = tok
                    break
            if not action:
                return None

    if action == "CELL" and cell is None:
        action = "AMBIGUOUS"            # claimed a cell we couldn't validate -> fail loud upstream
    return NavDecision(overlay=overlay, action=action, cell=cell)


def _clarify_messages(base: list[dict], last_reply: str, ccols: int,
                      row_lo: int, row_hi: int) -> list[dict]:
    """Follow-up turn when the model's reply didn't parse: echo the bad reply back and
    restate the EXACT required format (REQ-549 mechanic 7 — showing the model its own
    off-format output is more productive than a blind re-request). The row range is the
    ACTUALLY VISIBLE row_lo-row_hi (not 1-row_hi, which invited out-of-range
    picks)."""
    last_col = index_to_col_label(ccols - 1)
    return base + [
        {"role": "assistant", "content": last_reply or "(empty)"},
        {"role": "user", "content": [{"type": "text", "text": (
            "Your previous reply was not in the required format. Reply with ONLY a JSON "
            'object: {"overlay": true|false, "action": "CELL"|"SCROLL_UP"|"SCROLL_DOWN"|'
            '"NOT_VISIBLE"|"AMBIGUOUS", "cell": "C11"}. Include "cell" only for CELL; it '
            f"is a grid cell, column A-{last_col}, row {row_lo}-{row_hi}. No prose — just "
            "the JSON.")}]},
    ]


async def _ask_nav(call_model: ModelFn, parts: list[tuple], ccols: int, row_lo: int,
                   row_hi: int, target: str, retries: int, trace: list[str],
                   cur: int) -> "tuple[NavDecision | None, int]":
    """Ask the model for the nav decision, FORGIVINGLY (REQ-549 mechanic 7): on an
    unparseable reply, RE-ASK rather than fail loud — first a PLAIN retry (re-send the
    same prompt), THEN clarify turns that echo the bad reply + restate the format,
    up to `retries`. Returns (NavDecision or None after all attempts, calls_used)."""
    base = _nav_messages(parts, ccols, row_lo, row_hi, target)
    last_reply = ""
    calls = 0
    for attempt in range(retries + 1):
        # attempt 0 = initial, attempt 1 = plain retry (same prompt), attempt >=2 = clarify.
        if attempt <= 1:
            msgs = base
        else:
            msgs = _clarify_messages(base, last_reply, ccols, row_lo, row_hi)
        reply = await call_model(msgs)
        calls += 1
        nav = parse_nav(reply, ccols, row_lo, row_hi)
        trace.append(f"nav cur={cur} rows={row_lo}-{row_hi} attempt={attempt} "
                     f"reply={reply!r} -> {nav}")
        if nav is not None:
            return nav, calls
        last_reply = reply
    return None, calls


# ── continuous-grid tile rendering (floor + sub-cell offset) ─────────────────

def _grid_tile(png: bytes, ccols: int, crows: int, cell_h: float, scroll_y: int,
               max_long: int, max_mp: int, scroll_x: int = 0,
               cell_w: float | None = None) -> tuple[Image.Image, int, int]:
    """Render the continuous grid on a full-viewport tile whose top is at absolute
    `scroll_y`. Rows are anchored to absolute document-Y: the tile top sits
    `frac = scroll_y % cell_h` into row `base_row = floor(scroll_y/cell_h)`, so the
    grid is drawn shifted up by `frac` (mechanic 2 — FLOOR + sub-cell offset, not
    round()). `cell_h` is in ORIGINAL viewport pixels; `fit_no_resize` may downscale
    the tile for API sharpness, so the pixel offset is scaled by the resize factor so
    the drawn grid still lines up. Returns (gridded, top_row_label, bottom_row_label)
    (labels 1-based — what the model sees)."""
    im = Image.open(io.BytesIO(png)).convert("RGB")
    h_orig = im.height
    w_orig = im.width
    # REQ-554: cell_w from a SHARED reference (when passed) so columns stay continuous even
    # if viewport WIDTH changes mid-step — symmetric with the shared cell_h. None -> own width.
    if cell_w is None:
        cell_w = w_orig / ccols                        # original-pixel column width
    base_row = int(math.floor(scroll_y / cell_h))      # 0-based row at the tile top
    frac = scroll_y - base_row * cell_h                # sub-cell offset (original px) [0, cell_h)
    base_col = int(math.floor(scroll_x / cell_w))      # REQ-554: 0-based col at the tile left
    frac_x = scroll_x - base_col * cell_w              # sub-cell x offset (original px)
    im, _ = fit_no_resize(im, max_long, max_mp)        # keep tiles API-sharp (may downscale)
    f = (im.height / h_orig) if h_orig else 1.0        # resize factor (1.0 if unchanged)
    fx = (im.width / w_orig) if w_orig else 1.0
    color, outline = pick_contrasting_color(im)
    # rows = crows full-viewport bands; render_grid's +2 sweep covers the partial
    # top/bottom bands the offset introduces. ch = H_scaled/crows == f*cell_h. REQ-554:
    # x_offset anchors COLUMNS to absolute doc-X so they continue across horizontal moves
    # (frac_x/base_col are 0 for the common full-width capture → byte-identical column grid).
    gridded, _, _ = render_grid(im, ccols, crows, color, outline,
                                col_start=base_col, row_start=base_row,
                                y_offset_px=frac * f, x_offset_px=frac_x * fx)
    top_label = base_row + 1
    # bottom_label must equal the LAST label render_grid actually paints, so parse_nav's
    # row_hi never advertises a row the model can't see. When frac>0 the
    # offset path paints crows+1 bands (one extra partial); when frac==0 render_grid
    # takes the default path and paints exactly crows bands. Match both.
    bottom_label = base_row + crows + (1 if frac > 0 else 0)
    return gridded, top_label, bottom_label


# ── the AI-driven grounding loop ─────────────────────────────────────────────

async def ground_target(capture: CaptureFn, scroll: ScrollFn, call_model: ModelFn,
                        target: str, cfg: dict | None = None) -> GroundedClick:
    """End-to-end generic grounding (REQ-549, mechanic 8 — GRID ONLY, NEVER pixels).
    AI-driven incremental mosaic: start from the current view, let the model scroll
    toward the target, locate the global CELL on the continuous grid (Level-1), then a
    Level-2 grid ZOOM (a finer grid over that cell's neighborhood) for the precise click.
    No REQ-542/pixel refiner — the model only ever names grid cells. Returns the click
    pixel in the final live FRAME's space."""
    res = GroundedClick()
    ccols, crows = _cfg(cfg, "coarse_cols"), _cfg(cfg, "coarse_rows")
    max_nav = _cfg(cfg, "max_nav")
    eps = _cfg(cfg, "dedup_epsilon_px")
    max_long, max_mp = _cfg(cfg, "no_resize_long_edge"), _cfg(cfg, "no_resize_megapixels")

    png, sy = await capture()
    im0 = Image.open(io.BytesIO(png))
    vw, vh = im0.size
    cell_w, cell_h = vw / ccols, vh / crows
    if sy is None:
        # The FIRST capture is the anchor for the absolute-scrollY continuous
        # grid. Defaulting to 0 when the page is actually mid-scroll would mis-anchor
        # EVERY floor-based row label -> silently wrong clicks. Fail loud (No Silent
        # Defaults). Mid-navigation None is still absorbed by dy-delta (we have an
        # anchor by then); only the first frame is unrecoverable.
        res.fail = ("first capture returned no scrollY — cannot anchor the continuous grid "
                    "to absolute document-Y (would risk silently wrong clicks); fail loud")
        return res
    cur = int(sy)                                # current_live_scrollY
    tiles: dict[int, Tile] = {}

    def _store(p: bytes, s: int) -> int:
        im = Image.open(io.BytesIO(p))
        for k in tiles:                          # yo-yo dedup: same scrollY (±eps) = same tile
            if abs(k - s) <= eps:
                # Refresh the cached frame so the nav loop reasons on the
                # LATEST content (lazy-load/animation may have changed this scrollY).
                tiles[k] = Tile(png=p, scroll_y=k, width=im.width, height=im.height)
                return k
        tiles[s] = Tile(png=p, scroll_y=s, width=im.width, height=im.height)
        return s

    cur = _store(png, cur)
    # REQ-549 mechanic: max_nav is a SHARED TOTAL scroll budget
    # across BOTH discovery and reposition, not per-phase — so a single step can
    # never scroll more than max_nav times even in the worst case.
    scrolls_left = max_nav

    for turn in range(max_nav + 1):
        ordered = sorted(tiles.values(), key=lambda t: t.scroll_y)
        parts: list[tuple] = []
        row_lo, row_hi = math.inf, -math.inf
        for t in ordered:
            g, lo, hi = _grid_tile(t.png, ccols, crows, cell_h, t.scroll_y, max_long, max_mp)
            parts.append((g, lo, hi))
            row_lo, row_hi = min(row_lo, lo), max(row_hi, hi)

        # REQ-549 mechanic 7: forgiving parse + bounded re-ask/clarify before fail-loud.
        nav, used = await _ask_nav(call_model, parts, ccols, int(row_lo), int(row_hi),
                                   target, _cfg(cfg, "max_parse_retries"), res.trace, cur)
        res.calls += used
        if nav is None:
            res.fail = ("navigation reply unparseable after retries + clarify — fail loud "
                        "(no silent guess)")
            return res

        if nav.action == "NOT_VISIBLE":
            if nav.overlay:
                # REQ-549 mechanic 5: a modal is active and the target
                # isn't in it -> it's below the modal's own fold. We must NOT page-
                # scroll (would move the background); internal-modal scroll is the
                # deferred extension work. Fail loud, do not abstain.
                res.fail = ("overlay/modal active and target NOT_VISIBLE within it — likely "
                            "below the modal's own fold; internal-modal scroll needs the "
                            "extension cascade-variant (deferred), fail loud")
                return res
            res.abstain = "NOT_VISIBLE"
            return res
        if nav.action == "AMBIGUOUS":
            res.fail = "navigation AMBIGUOUS — model saw the target but could not pick a cell"
            return res

        if nav.action in ("SCROLL_UP", "SCROLL_DOWN"):
            if nav.overlay:
                # Overlay active but the target is off the current view -> below the
                # modal's own fold. Page scroll would move the background (the bug);
                # internal-modal scroll needs the extension cascade-variant (deferred).
                res.fail = ("overlay/modal active but target below its fold — internal-modal "
                            "scroll needs the extension cascade-variant (deferred)")
                return res
            if scrolls_left <= 0:
                res.fail = (f"scroll budget (max_nav={max_nav}) exhausted during discovery "
                            "— fail loud (no runaway scrolling)")
                return res
            direction = "up" if nav.action == "SCROLL_UP" else "down"
            out = await scroll(direction)
            scrolls_left -= 1
            npng, nsy = await capture()
            if nsy is None:
                # No scrollY from the capture — fall back to the scroll
                # delta. This accumulates rounding drift if scrollY is PERSISTENTLY
                # missing, so make it loud (the demo path always has scrollY).
                nsy = cur + int(out.dy or 0)
                res.trace.append("WARN: scroll capture had no scrollY; using dy-delta "
                                 "fallback (drift risk if persistent)")
            else:
                nsy = int(nsy)
            if abs(nsy - cur) <= eps:
                # The requested scroll did not move the window: page end, or an
                # inner-container/native scroll we don't drive. Circuit-break (no
                # silent spin, no background scroll).
                res.fail = (f"requested {direction}-scroll did not change scrollY "
                            f"({cur}->{nsy}) — page end or inner-container scroll (fail loud)")
                return res
            cur = _store(npng, nsy)
            continue

        if nav.action == "CELL" and nav.cell is not None:
            col, grow = nav.cell                       # grow is 1-based global row
            abs_y = (grow - 0.5) * cell_h              # absolute document-Y of the cell center
            abs_x = (col + 0.5) * cell_w               # x has no scroll offset (vertical mosaic)
            in_view = cur <= abs_y < cur + vh
            if not in_view:
                if nav.overlay:
                    res.fail = ("overlay active but the chosen cell is outside the current "
                                "view (below the modal fold) — deferred")
                    return res
                reached, cur, frame, scrolls_left = await _reposition_to(
                    scroll, capture, abs_y, vh, cur, eps, scrolls_left, res.trace)
                if not reached:
                    res.fail = ("could not bring the target into view (shared scroll budget "
                                "exhausted, document end, or inner-container scroll)")
                    return res
                fpng, fsy = frame
                fsy = int(fsy) if fsy is not None else cur
            else:
                fpng, fsy = await capture()
                fsy = int(fsy) if fsy is not None else cur
                cur = fsy

            # Stale-cur drift: vy is recomputed against the FRESH capture's
            # scrollY (fsy), not the stale `cur` used for the in_view decision — so a
            # scroll shift between the decision and the capture is reflected here. If the
            # target left the frame entirely -> fail loud below; a sub-cell shift is
            # absorbed by the Level-2 zoom's neighborhood crop.
            vy = abs_y - fsy
            vx = abs_x
            if not (0 <= vy < vh):
                res.fail = f"target row not in frame after positioning (vy={vy:.0f}, vh={vh})"
                return res
            return await _zoom_refine(call_model, fpng, vx, vy, cell_w, cell_h, target, res, cfg,
                                      fsy=int(fsy))

        res.fail = f"unknown navigation action {nav.action!r}"
        return res

    res.fail = f"navigation cap ({max_nav}) reached without grounding — fail loud"
    return res


async def ground_at_cell(capture: CaptureFn, scroll: ScrollFn, call_model: ModelFn,
                         target: str, col: int, grow: int, cell_w: float, cell_h: float,
                         cfg: dict | None = None) -> GroundedClick:
    """REQ-555: ground a click at the cell the AGENT already located on its accumulated
    mosaic (REQ-554) — grounding REFINES, it does NOT re-discover. The agent did the hard
    correlation (read a column header in one view, the target row in another) and named the
    single global CELL; this path USES that and never re-derives the row/column (which is
    exactly where the two halves get separated and one is lost — the step-9 header-not-row
    bug). `col` is 0-based, `grow` 1-based global row; `cell_w`/`cell_h` are the mosaic's
    SHARED grid scale (the anchor view size / coarse cols|rows), so the cell maps to the SAME
    absolute document position the agent read off the grid. We map cell -> document (vx,vy),
    bring the row into the live frame if needed (directional reposition — REUSING the agent's
    location, not searching), then run the REQ-552 Level-2 ZOOM for the precise pixel. The
    `_ask_nav` multi-tile re-discovery of `ground_target` is NOT in this path (criteria 1-2);
    grounding only adds pixel precision (criterion 3). Fails loud on a missing scrollY, a
    row that cannot be brought into frame, or a row off-frame after positioning (criterion 5)."""
    res = GroundedClick()
    eps = _cfg(cfg, "dedup_epsilon_px")
    budget = _cfg(cfg, "max_nav")
    png, sy = await capture()
    vw, vh = Image.open(io.BytesIO(png)).size
    if sy is None:
        # No Silent Defaults: the agent's row is a GLOBAL (absolute-document) row; without the
        # live frame's scrollY we cannot tell whether it is in view or place the zoom. Fail loud.
        res.fail = ("REQ-555: first capture returned no scrollY — cannot place the agent's "
                    "located cell on absolute document-Y (fail loud, no silent default)")
        return res
    cur = int(sy)
    abs_y = (grow - 0.5) * cell_h               # document-Y center of the agent's cell
    abs_x = (col + 0.5) * cell_w                # document-X center (vertical mosaic: no x scroll)
    res.trace.append(f"REQ-555 cell=(col{col},row{grow}) -> abs=({abs_x:.0f},{abs_y:.0f}) "
                     f"cell_wh=({cell_w:.1f},{cell_h:.1f}) cur={cur} vh={vh}")
    if cur <= abs_y < cur + vh:
        fpng, fsy = png, cur                    # the row is already in the just-captured live frame
    else:
        reached, cur, frame, _left = await _reposition_to(
            scroll, capture, abs_y, vh, cur, eps, budget, res.trace)
        if not reached:
            res.fail = ("REQ-555: could not bring the agent-located cell into view "
                        "(scroll budget exhausted, document end, or inner-container scroll)")
            return res
        fpng, _fsy = frame
        fsy = int(_fsy) if _fsy is not None else cur
    # Stale-dim: the bounds checks AND the zoom run on the FINAL frame (fpng), which
    # after a reposition may differ in size from the initial capture (sticky-header collapse,
    # resize). Re-derive vw/vh from fpng so the checks aren't against stale dimensions (REQ-554
    # per-tile dimension discipline). In the in-view case fpng == png, so this is a no-op.
    vw, vh = Image.open(io.BytesIO(fpng)).size
    # Stale-cur drift: vy is against the FRAME's scrollY, so a shift between
    # the in-view decision and the capture is reflected; a row that left the frame -> fail loud.
    vy = abs_y - fsy
    # scrollX is intentionally omitted: this is a VERTICAL mosaic (document scroll is vertical;
    # the continuous grid's columns carry no scroll offset) — vx == abs_x EXACTLY mirrors
    # ground_target (line: `abs_x = (col + 0.5) * cell_w; vx = abs_x`). The capture contract
    # returns (png, scrollY) only — there is no scrollX to subtract here or in ground_target.
    vx = abs_x
    if not (0 <= vy < vh):
        res.fail = (f"REQ-555: agent-located row not in frame after positioning "
                    f"(vy={vy:.0f}, vh={vh}) — fail loud")
        return res
    # Symmetry with the vy check: a vx outside the frame means the column is not in
    # this viewport — under the vertical-mosaic assumption it should always be in range (col <
    # ccols and cell_w == anchor_w/ccols), so out-of-range signals a horizontal-scroll layout
    # this path does not support. Fail loud rather than zoom an empty/edge region.
    if not (0 <= vx < vw):
        res.fail = (f"REQ-555: agent-located column not in frame (vx={vx:.0f}, vw={vw}) — fail "
                    f"loud (vertical-mosaic assumption; horizontal scroll unsupported on this path)")
        return res
    # REQ-556: refine within the agent's ALREADY-established cell using a finer view of the SAME
    # mosaic grid (parent identity 'H8' visible; no column-header re-matching) — NOT the legacy
    # skip-numbered zoom (which re-identifies the column from a gutter that can be off-frame).
    return await _refine_at_cell(call_model, fpng, vx, vy, cell_w, cell_h, col, grow, target, res,
                                 cfg, fsy=int(fsy))


async def _reposition_to(scroll: ScrollFn, capture: CaptureFn, target_y: float,
                         vh: int, cur: int, eps: int, budget: int,
                         trace: list[str]) -> tuple[bool, int, tuple[bytes, int | None], int]:
    """Scroll from the CURRENT position toward `target_y` (absolute doc-Y) until it is
    inside the viewport — directional, never reset-to-top (mechanic 3; there is no
    absolute scrollTo in the extension). `budget` is the SHARED remaining scroll budget
 — reposition spends from it and returns what's left, so discovery +
    reposition together never exceed max_nav scrolls. Returns
    (reached, scroll_y, (png, scroll_y), budget_left)."""
    last: tuple[bytes, int | None] | None = None
    while budget > 0:
        if cur <= target_y < cur + vh:
            if last is None:
                last = await capture()
                ls = last[1]
                cur = int(ls) if ls is not None else cur
            return True, cur, last, budget
        direction = "down" if target_y >= cur + vh else "up"
        out = await scroll(direction)
        budget -= 1
        npng, nsy = await capture()
        nsy = int(nsy) if nsy is not None else cur + int(out.dy or 0)
        trace.append(f"reposition {direction}: {cur}->{nsy} (target_y={target_y:.0f}, "
                     f"budget_left={budget})")
        if abs(nsy - cur) <= eps:
            return (cur <= target_y < cur + vh), cur, (npng, nsy), budget
        cur = nsy
        last = (npng, nsy)
    return (cur <= target_y < cur + vh), cur, (last or await capture()), budget


# REQ-552 context-aware target rewriting. If the target names a matrix ROW
# and COLUMN, restate it as an explicit row/column instruction so the model matches the
# carried gutters directly instead of re-parsing free text mid-zoom. Conservative — only
# rewrites on a clear matrix pattern; lone (non-matrix) targets pass through unchanged.
# Patterns REQUIRE a matrix anchor so a plain "Submit for review" / "Search for
# products" / "Submit button for X" can NEVER be hijacked into a matrix instruction. The
# grid words are checkbox/option/radio/cell ONLY (NOT "button" — "X button for Y" is common
# non-matrix); the bare "<col> for <row>" form must END in "question"/"row" (the Google-Forms
# matrix phrasing) to match.
_MATRIX_TARGET_PATTERNS = [
    # "the Rarely checkbox in the DRA - ... row"  /  "Rarely option for the DRA row"
    re.compile(r"^(?:the\s+)?['\"]?(?P<col>.+?)['\"]?\s+(?:checkbox|option|radio|cell)\s+"
               r"(?:in|for|on|under)\s+(?:the\s+)?(?:row\s+)?['\"]?(?P<row>.+?)['\"]?(?:\s+row)?$",
               re.I),
    # "Rarely for DCA question"  /  "Rarely for the DCA row" — must end in question|row
    re.compile(r"^['\"]?(?P<col>.+?)['\"]?\s+for\s+(?:the\s+)?['\"]?(?P<row>.+?)['\"]?\s+"
               r"(?:question|row)$", re.I),
]


def rewrite_target(target: str) -> str:
    """REQ-552: if `target` names a matrix ROW + COLUMN, restate it explicitly so the
    model matches the carried left/top gutters directly. Falls back to the original
    target unchanged (lone, non-matrix targets have no row/column).

    Deliberate trade-off: the patterns are CONSERVATIVE — they require a
    matrix anchor, so a plain "Submit for review" is never hijacked (over-matching is
    DANGEROUS: it injects false row/column framing). The cost is that an anchorless phrasing
    like "Click DRA Rarely" is NOT rewritten — but that is HARMLESS: the rewrite is only
    PRIMING; the carried gutters (the real step-7 fix) still show the labels, and the zoom
    prompt mentions them whenever they're attached. So we never loosen these to catch
    anchorless intersections — under-match degrades gracefully, over-match regresses."""
    t = (target or "").strip()
    for pat in _MATRIX_TARGET_PATTERNS:
        m = pat.match(t)
        if m:
            row, col = m.group("row").strip(), m.group("col").strip()
            # A UI-container word as the "row" (e.g. "Cancel option in the modal")
            # is NOT a matrix row — don't prime a bogus row label. Reject those.
            if re.search(r"\b(modal|dialog|popup|menu|panel|page|screen|window|sidebar|toolbar)\b",
                         row, re.I):
                continue
            if row and col and row.lower() != col.lower():
                # Do NOT hardcode "checkbox" — the match may be an option/radio/cell.
                # Generic "the target" keeps the original semantics; the original step is
                # appended verbatim so the element type is never lost.
                return (f"Find the target at the row labeled '{row}' (match it in the LEFT "
                        f"gutter) and the column labeled '{col}' (match it in the TOP gutter). "
                        f"Original step: {target}")
    return target


def _refine_messages(model_img: Image.Image, parent: str, target: str, fine: int,
                     has_row_gutter: bool = False) -> list[dict]:
    """REQ-556 PARENT-ANCHORED refine prompt. The zoom carries the SAME mosaic grid (column
    LETTERS along top/bottom, row NUMBERS along left/right) so the model can SEE this is cell
    `parent` (e.g. 'H8') and its neighbours; each cell is divided into a fine sub-grid. The model
    REFINES within the already-established cell — it is NOT asked to re-identify the column/row
    (REQ-556 criterion 3), and abstains ONLY if the target element is genuinely absent from the
    region (a coarse-level error), never because a distant header is off-frame."""
    row_hint = (" A LEFT gutter shows the form's ROW labels for these rows — use it to confirm you "
                "are on the right row." if has_row_gutter else "")
    q = (f"This is a ZOOMED, finer view of the SAME grid around cell {parent}, which has already "
         f"been located as the target's cell. The grid continues unchanged: columns are still "
         f"labeled by LETTER (A, B, C, ...) along the TOP and BOTTOM, rows by NUMBER along the LEFT "
         f"and RIGHT — so you can see this is cell {parent} (with its neighbours around it). Each "
         f"cell is now divided into a {fine}x{fine} fine sub-grid; the small digits 0..{fine - 1} "
         f"along the edges index the fine sub-columns and sub-rows WITHIN a cell.{row_hint}\n"
         f"Target: {target}\n"
         f"You do NOT need to re-identify the column or row — the cell is already {parent}. Only "
         f"refine WHERE inside it the target sits. Reply with ONLY the fine cell on the target's "
         f"CENTER as <CELL>.<fine-col><fine-row>, e.g. {parent}.21 (fine-column 2, fine-row 1 inside "
         f"{parent}). Reply NONE only if the target element is genuinely not present in this region "
         f"at all.")
    return [{"role": "user", "content": [
        {"type": "text", "text": q},
        {"type": "image_url",
         "image_url": {"url": f"data:image/png;base64,{b64_png(model_img)}", "detail": "high"}},
    ]}]


async def _refine_at_cell(call_model: ModelFn, frame: bytes, vx: float, vy: float,
                          cell_w: float, cell_h: float, col: int, grow: int, target: str,
                          res: GroundedClick, cfg: dict | None, fsy: int = 0) -> GroundedClick:
    """REQ-556 refinement on the agent-located-cell path: a finer view of the SAME mosaic grid
    that visibly preserves the parent cell's identity (column LETTER + row NUMBER, e.g. 'H8') and
    adds a fine sub-grid, so the model REFINES within the established cell without re-identifying
    the column from a header that may be off-frame (the step-9 bug). No carried column-header
    gutter. `col` is 0-based; `grow` is the 1-based mosaic row label of the agent's cell."""
    im = Image.open(io.BytesIO(frame)).convert("RGB")
    W, H = im.size
    fine = _cfg(cfg, "fine_per_coarse")
    # REQ-556 precision fix (step-3 "Clear form" clicked ~140px low: the model picked fine sub-row 3
    # when the target was at sub-row 1). The agent ALREADY located the cell, so the refine only needs
    # a TIGHT neighborhood — a wide ±1.5-cell crop (the legacy _zoom_refine value) shows ~3x3 coarse
    # cells = ~12x12 fine cells, and the model miscounts which sub-row the target is in. Use a TIGHTER,
    # ASYMMETRIC neighborhood: the target row dominates vertically (so the sub-row is unambiguous)
    # while keeping enough horizontal width for a target that spans into a neighbor column (e.g.
    # "Clear form" straddles I/J). Separate from _zoom_refine's zoom_cells_half (legacy path unchanged).
    half_x = _cfg(cfg, "refine_cells_half_x")
    half_y = _cfg(cfg, "refine_cells_half_y")
    hw, hh = cell_w * half_x, cell_h * half_y
    cx0, cy0 = max(0, int(vx - hw)), max(0, int(vy - hh))
    cx1, cy1 = min(W, int(vx + hw)), min(H, int(vy + hh))
    crop = im.crop((cx0, cy0, cx1, cy1))
    col_lo = int(cx0 // cell_w)
    n_cols = max(1, math.ceil(cx1 / cell_w) - col_lo)
    row_lo = int((fsy + cy0) // cell_h)               # 0-based global coarse row index
    n_rows = max(1, math.ceil((fsy + cy1) / cell_h) - row_lo)
    # Renderable fine grid (>= ~2px/fine cell) else fail loud (No Silent Defaults).
    if crop.width < 2 * n_cols * fine or crop.height < 2 * n_rows * fine:
        res.fail = (f"refine: crop {crop.width}x{crop.height} too small for a "
                    f"{n_cols * fine}x{n_rows * fine} fine grid (edge-clamped) — fail loud")
        return res
    color, outline = pick_contrasting_color(crop)
    gridded, fcw, fch, _pad = render_refine_grid(
        crop, col_lo, n_cols, row_lo, n_rows, fine, color, outline)
    # REQ-556: KEEP the LEFT (row-label) gutter — the row label is IN the target frame (the agent
    # scrolled to the row), so it has none of the off-frame problem of the column-header (TOP)
    # gutter, which is DROPPED. The row label (e.g. "BCSQLS") disambiguates adjacent matrix rows
    # the narrow column crop would otherwise lose. Same bounded crop + dark-theme guard as _zoom_refine.
    left_strip = None
    if cx0 > 0:
        ls = im.crop((0, cy0, cx0, cy1))
        bb = content_bbox(ls)
        if ls.width > 80 and dark_ratio(ls) > 0.5:
            res.trace.append(f"WARN: refine left-gutter {dark_ratio(ls):.0%} dark — dark theme; dropping")
        elif bb:
            left_strip = ls.crop((bb[0], 0, min(ls.width, bb[2] + 6), ls.height))
        elif ls.width <= 80:
            left_strip = ls
        else:
            res.trace.append(f"WARN: refine left-gutter blank ({ls.width}px) — no row labels; dropping")
    if left_strip is not None:
        gridded = compose_gutters(gridded, left_strip, None,
                                  inner=(_pad, _pad, crop.width, crop.height))
    parent = f"{index_to_col_label(col)}{grow}"
    # No rewrite_target / NO top column-header gutter here: those inject the "match the column in the
    # TOP gutter" header dependence REQ-556 removes on this path. The raw target + the visible parent
    # label + the in-frame row-label gutter suffice.
    msgs = _refine_messages(gridded, parent, target, fine, has_row_gutter=left_strip is not None)
    retries = _cfg(cfg, "max_parse_retries")
    ans, reply = None, ""
    for attempt in range(retries + 1):
        res.calls += 1
        reply = await call_model(msgs)
        ans = parse_refine_cell(reply, col_lo, n_cols, row_lo, n_rows, fine, trace=res.trace)
        res.trace.append(f"refine attempt={attempt} parent={parent} crop=({cx0},{cy0},{cx1},{cy1}) "
                         f"coarse=col{col_lo}+{n_cols} row{row_lo}+{n_rows} fine={fine} "
                         f"reply={reply!r} -> {ans}")
        if ans:
            break
    if not ans:
        res.fail = (f"refine: model did not name a valid fine cell inside {parent} after "
                    f"{retries + 1} tries (last reply={reply!r})")
        return res
    px, py = refine_cell_to_crop_px(ans, col_lo, row_lo, fcw, fch, fine)
    res.pixel = (min(W - 1, cx0 + int(px)), min(H - 1, cy0 + int(py)))   # crop -> frame
    res.frame_png = frame
    res.trace.append(f"refine cell={ans} -> pixel={res.pixel}")
    return res


def _zoom_messages(model_img: Image.Image, target: str, has_gutters: bool = True) -> list[dict]:
    """REQ-552 Level-2 zoom prompt. ONE continuous skip-numbered plane: columns
    labeled `X<n>` along the TOP and BOTTOM, rows `Y<n>` along the LEFT and RIGHT
    (bold lines = coarse anchors, thin lines = finer subdivisions of the SAME
    numbering). The model grounds ONE cell. NEVER pixels; do NOT assert the target is
    centered (an edge-clamped crop can push it off-center).

    The gutter instruction is CONDITIONAL on `has_gutters` — for a lone
    target (no rewrite) or an edge crop with no strips attached, claiming gutters that
    aren't there would confuse the model and could regress coarse-only grounding."""
    gutter_hint = ""
    if has_gutters:
        gutter_hint = (" When the image has a LEFT gutter (the form's ROW labels) and/or a TOP "
                       "gutter (its COLUMN headers), first match the target's ROW to the LEFT-gutter "
                       "label and its COLUMN to the TOP-gutter header.")
    q = (f"This is a ZOOMED close-up around a target you already located, with a FINE grid. "
         f"Columns are labeled X<n> along the TOP and BOTTOM edges; rows Y<n> along the LEFT "
         f"and RIGHT edges (BOLD lines are coarse anchors, THIN lines are finer subdivisions "
         f"of the SAME numbering).{gutter_hint}\n"
         f"Target: {target}\n"
         f"Reply with ONLY the single grid cell sitting on the target's center, e.g. 'X72Y113'. "
         f"If you genuinely cannot see the target here, reply NONE.")
    return [{"role": "user", "content": [
        {"type": "text", "text": q},
        {"type": "image_url",
         "image_url": {"url": f"data:image/png;base64,{b64_png(model_img)}", "detail": "high"}},
    ]}]


async def _zoom_refine(call_model: ModelFn, frame: bytes, vx: float, vy: float,
                       cell_w: float, cell_h: float, target: str,
                       res: GroundedClick, cfg: dict | None, fsy: int = 0) -> GroundedClick:
    """REQ-552 (supersedes mechanic 8) — Level-2 grid ZOOM on ONE continuous
    skip-numbered plane, with the form's row/column labels carried in as gutters.
    The Level-1 grid located the cell at (vx,vy) in the frame (fsy = the frame's
    absolute scrollY, so a coarse-row label is global/relatable). We crop a small
    ±zoom_cells_half-cell neighborhood, draw the skip-numbered fine grid (coarse
    lines bold, revealed-fine lines thin), paste the row-label/column-header strips
    cropped from the SAME frame as left/top gutters, and ask the model to name ONE
    fine cell. Its CENTER is the click point — the only pixel is that deterministic
    cell→coordinate translation (NOT model pixel grounding). The gutters fix the
    matrix row-identity failure (step 7); the skip labels keep the zoom relatable to
    the mosaic; the ±cell neighborhood corrects a ±1-cell Level-1 error."""
    im = Image.open(io.BytesIO(frame)).convert("RGB")
    W, H = im.size
    half = _cfg(cfg, "zoom_cells_half")
    fpc = _cfg(cfg, "fine_per_coarse")
    hw, hh = cell_w * half, cell_h * half
    cx0, cy0 = max(0, int(vx - hw)), max(0, int(vy - hh))
    cx1, cy1 = min(W, int(vx + hw)), min(H, int(vy + hh))
    crop = im.crop((cx0, cy0, cx1, cy1))
    # Global coarse-cell span of the crop (X has no scroll offset; rows are offset by
    # the frame's absolute scrollY so the skip labels match Level-1's global rows).
    col_lo = int(cx0 // cell_w)
    ncc = max(1, math.ceil(cx1 / cell_w) - col_lo)
    row_lo = int((fsy + cy0) // cell_h)
    nrc = max(1, math.ceil((fsy + cy1) / cell_h) - row_lo)
    # The fine grid must be renderable (≥ ~2px per fine cell), else fail loud (No
    # Silent Defaults) — a degenerate edge-clamped crop can't carry a usable zoom.
    if crop.width < 2 * ncc * fpc or crop.height < 2 * nrc * fpc:
        res.fail = (f"zoom: crop {crop.width}x{crop.height} too small for a "
                    f"{ncc * fpc}x{nrc * fpc} fine grid (edge-clamped) — fail loud")
        return res
    color, outline = pick_contrasting_color(crop)
    gridded, zcw, zch, _pad = render_skip_zoom_grid(
        crop, col_lo, ncc, row_lo, nrc, fpc, color, outline)
    # REQ-552 matrix fix: carry the form's labels as gutters cropped from the SAME
    # frame, tightly BOUNDED (vision-only) so they don't swallow the whole page. LEFT
    # gutter = the crop's full Y range, narrowed to the row-label text via content_bbox
    # (drops the empty left margin). TOP gutter = the nearest band ABOVE the crop
    # (bounded height), trimmed to its content top so the column headers sit just above
    # the body. Absent/blank strips → no gutter (lone targets need none).
    left_strip = top_strip = None
    if cx0 > 0:
        ls = im.crop((0, cy0, cx0, cy1))
        bb = content_bbox(ls)
        if ls.width > 80 and dark_ratio(ls) > 0.5:
            # MOST of the strip is dark -> a dark THEME (bg=235 assumes
            # dark-on-light), so the bbox is meaningless. DROP rather than squash a huge
            # strip into the zoom. A long row LABEL on white has a LOW dark ratio, so it is
            # NOT caught here and is kept/trimmed below (the verbose-label case we fix).
            res.trace.append(f"WARN: left-gutter is {dark_ratio(ls):.0%} dark ({ls.width}px) — "
                             "dark theme; DROPPING the left gutter")
        elif bb:
            left_strip = ls.crop((bb[0], 0, min(ls.width, bb[2] + 6), ls.height))
        elif ls.width <= 80:
            left_strip = ls                          # already narrow — keep as the gutter
        else:
            res.trace.append(f"WARN: left-gutter blank ({ls.width}px) — no row labels; dropping")
    if cy0 > 0:
        th = min(cy0, max(40, int(crop.height * 0.45)))
        ts = im.crop((cx0, cy0 - th, cx1, cy0))
        if ts.height > 30 and dark_ratio(ts) > 0.5:
            # Symmetry with the left gutter — a dark THEME makes the top strip all
            # dark too; dropping it avoids vertical squashing of the zoom.
            res.trace.append(f"WARN: top-gutter is {dark_ratio(ts):.0%} dark — dark theme; "
                             "DROPPING the top gutter")
        else:
            bb = content_bbox(ts)
            if bb:
                # Asymmetric trim (top blank only) — preserves the BOTTOM-most band
                # (the column headers, nearest the crop) at natural aspect; a symmetric trim
                # would union a banner+headers and squash both on resize.
                ts = ts.crop((0, bb[1], ts.width, ts.height))
            top_strip = ts
    has_gutters = left_strip is not None or top_strip is not None
    # Align the gutters to the GRID (inset by _pad inside the body), not the
    # padded body, so headers sit over their real columns and aren't stretched.
    model_img = compose_gutters(gridded, left_strip, top_strip,
                                inner=(_pad, _pad, crop.width, crop.height))
    # Forgiving parse + bounded PLAIN retry:
    # a NONE reply is a legitimate "not in this close-up" miss, not a format error.
    # Rewrite the target into an explicit row/column instruction first;
    # Tell the model about gutters ONLY when some were actually attached.
    msgs = _zoom_messages(model_img, rewrite_target(target), has_gutters)
    retries = _cfg(cfg, "max_parse_retries")
    ans, reply = None, ""
    for attempt in range(retries + 1):
        res.calls += 1
        reply = await call_model(msgs)
        ans = parse_skip_cell(reply, col_lo, ncc, row_lo, nrc, fpc, trace=res.trace)
        res.trace.append(f"zoom attempt={attempt} crop=({cx0},{cy0},{cx1},{cy1}) "
                         f"coarse=col{col_lo}+{ncc} row{row_lo}+{nrc} fpc={fpc} "
                         f"reply={reply!r} -> {ans}")
        if ans:
            break
    if not ans:
        res.fail = (f"zoom: model did not name a valid fine cell on the target after "
                    f"{retries + 1} tries (last reply={reply!r})")
        return res
    px, py = skip_cell_to_crop_px(ans["col_coarse"], ans["col_sub"], ans["row_coarse"],
                                  ans["row_sub"], col_lo, row_lo, zcw, zch, fpc)
    # Clamp into the frame — on a non-divisible edge-clamped crop the last cell's
    # center can round up to exactly the crop width, which would click 1px out of bounds.
    res.pixel = (min(W - 1, cx0 + int(px)), min(H - 1, cy0 + int(py)))   # crop -> frame
    res.frame_png = frame
    res.trace.append(f"zoom cell={ans} -> pixel={res.pixel}")
    return res
