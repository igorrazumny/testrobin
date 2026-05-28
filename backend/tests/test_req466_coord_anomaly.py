"""REQ-466 — `_check_coord_space_anomaly` log-only confusion-detection.

Log-only heuristic — the function returns None unconditionally; the
testable side-effect is whether `logger.warning` was called with the
'coord_space_confusion_suspected' message.  Tests use caplog to capture.

dpr param became optional; this suite exercises both
shapes (with and without DPR provided).
"""

import logging

import pytest

from backend.agent_orchestrator import _check_coord_space_anomaly


def _confusion_logged(caplog):
    """Return True if any captured record has the warning marker."""
    return any(
        "coord_space_confusion_suspected" in record.getMessage()
        for record in caplog.records
    )


class TestNoConfusion:
    """Image and viewport dims close enough that no confusion is possible."""

    def test_identity_dims_no_warning(self, caplog):
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=400, y=300,
                image_width=1280, image_height=720,
                inner_width=1280, inner_height=720,
                step_idx=0,
            )
        assert not _confusion_logged(caplog)

    def test_within_5pct_no_warning(self, caplog):
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=400, y=300,
                image_width=1340, image_height=755,  # 4.7% larger
                inner_width=1280, inner_height=720,
                step_idx=0,
            )
        assert not _confusion_logged(caplog)


class TestConfusionDetected:
    """Image materially larger than viewport AND coord fits CSS space → warn."""

    def test_retina_2x_with_css_coord(self, caplog):
        # Retina: 2560×1440 screenshot, 1280×720 viewport. Model emitted
        # (400, 300) — a perfectly valid CSS coord, but on the 2× image
        # this would click the top-left quadrant. Should warn.
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=400, y=300,
                image_width=2560, image_height=1440,
                inner_width=1280, inner_height=720,
                step_idx=2,
            )
        assert _confusion_logged(caplog)

    def test_warn_includes_step_number(self, caplog):
        # step_idx is zero-based internally; log uses idx+1 (1-based).
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=200, y=150,
                image_width=2560, image_height=1440,
                inner_width=1280, inner_height=720,
                step_idx=4,
            )
        assert any("step=5" in r.getMessage() for r in caplog.records)


class TestCoordOutsideCss:
    """Coord doesn't fit CSS viewport → no warning even with large image."""

    def test_coord_outside_css_no_warning(self, caplog):
        # Coord (2000, 1000) is well within image (2560×1440) but outside
        # CSS viewport (1280×720) — model was in image space, no confusion.
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=2000, y=1000,
                image_width=2560, image_height=1440,
                inner_width=1280, inner_height=720,
                step_idx=0,
            )
        assert not _confusion_logged(caplog)


class TestDegenerate:
    """Degenerate inputs short-circuit safely."""

    def test_zero_image_width(self, caplog):
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=400, y=300,
                image_width=0, image_height=1440,
                inner_width=1280, inner_height=720,
                step_idx=0,
            )
        assert not _confusion_logged(caplog)

    def test_negative_viewport(self, caplog):
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=400, y=300,
                image_width=2560, image_height=1440,
                inner_width=-1, inner_height=720,
                step_idx=0,
            )
        assert not _confusion_logged(caplog)


class TestDprOptional:
    """dpr parameter is now optional."""

    def test_dpr_none_still_detects_confusion(self, caplog):
        # No DPR known — still warns based on scale_x/scale_y alone.
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=400, y=300,
                image_width=2560, image_height=1440,
                inner_width=1280, inner_height=720,
                step_idx=0,
                dpr=None,
            )
        assert _confusion_logged(caplog)
        assert any("dpr=unknown" in r.getMessage() for r in caplog.records)

    def test_dpr_high_with_safe_scales_skips_warn(self, caplog):
        # Image dims close to viewport AND DPR=1: no confusion.
        with caplog.at_level(logging.WARNING):
            _check_coord_space_anomaly(
                x=400, y=300,
                image_width=1280, image_height=720,
                inner_width=1280, inner_height=720,
                step_idx=0,
                dpr=1.0,
            )
        assert not _confusion_logged(caplog)
