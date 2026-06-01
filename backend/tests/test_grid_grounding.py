"""REQ-542 tests for backend/grid_grounding.locate_click_target (orchestrator).

The model HTTP call is stubbed (canned replies in order), so these are fully
deterministic. Live-model correctness is the manual validation gate in the REQ.
"""
from __future__ import annotations

import io

from PIL import Image

from backend import grid_grounding as gg


def _png(w=2056, h=2226, color="white") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


class _Stub:
    """Returns canned replies in order; records call count."""
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = 0

    def __call__(self, messages):
        a = self.answers[self.calls] if self.calls < len(self.answers) else "AMBIGUOUS"
        self.calls += 1
        return a


def test_locate_returns_pixel_in_original_space_and_deterministic():
    cfg = {"fine_cell_stop_px": 99999}  # stop after one fine pass -> single deterministic result
    r1 = gg.locate_click_target(_png(), "Monthly checkbox for the DRA row", _Stub(["G11", "F7"]), cfg)
    assert r1.ok and r1.pixel is not None
    x, y = r1.pixel
    assert 0 <= x < 2056 and 0 <= y < 2226            # ORIGINAL full-res space (invariant 3)
    assert 800 < x < 1400 and 1500 < y < 2100         # within the coarse G11 region, not whole page
    r2 = gg.locate_click_target(_png(), "Monthly checkbox for the DRA row", _Stub(["G11", "F7"]), cfg)
    assert r1.pixel == r2.pixel                        # determinism (invariant 4)


def test_locate_coarse_not_visible_abstains():
    r = gg.locate_click_target(_png(), "a nonexistent button", _Stub(["NOT_VISIBLE"]))
    assert r.abstain == "NOT_VISIBLE" and r.pixel is None and r.fail is None


def test_locate_coarse_ambiguous_fails_loudly():
    r = gg.locate_click_target(_png(), "one of many", _Stub(["AMBIGUOUS"]))
    assert r.fail and r.pixel is None and r.abstain is None


def test_locate_unparseable_coarse_fails():
    r = gg.locate_click_target(_png(), "x", _Stub(["I have no idea what you mean"]))
    assert r.fail and r.pixel is None


def test_locate_circuit_breaker_caps_calls():
    cfg = {"max_model_calls": 4, "fine_cell_stop_px": 99999}
    stub = _Stub(["G11", "WRONG_REGION", "G11", "WRONG_REGION", "G11", "WRONG_REGION"])
    r = gg.locate_click_target(_png(), "x", stub, cfg)
    assert r.pixel is None and r.fail is not None
    assert r.calls <= cfg["max_model_calls"]


def test_locate_wrong_region_redo_once_then_converges():
    cfg = {"fine_cell_stop_px": 99999}
    stub = _Stub(["G11", "WRONG_REGION", "C3", "F7"])     # coarse, fine-wrong, redo-coarse, fine-ok
    r = gg.locate_click_target(_png(), "x", stub, cfg)
    assert r.ok and r.pixel is not None and r.calls == 4


def test_locate_wrong_region_on_LAST_fine_pass_recovers():
    # Reproduces the prod step-4 failure: with the default stop_px the first fine
    # pass does NOT converge, so WRONG_REGION lands on the LAST pass. The redo
    # must still get a productive fine pass (max_calls 4->6 + passes give-back).
    # coarse -> fine(non-converged) -> fine WRONG_REGION -> re-coarse -> fine -> converge
    stub = _Stub(["G11", "F7", "WRONG_REGION", "C3", "F7"])
    r = gg.locate_click_target(_png(), "x", stub)   # default cfg (stop_px=12, max_calls=6)
    assert r.ok and r.pixel is not None
    assert r.calls <= 6 and r.fail is None
