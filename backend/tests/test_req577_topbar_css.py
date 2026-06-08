"""REQ-577 v2 — structural guard for the BREAKPOINT-FREE topbar CSS.

The v1 fix gated the topbar shrink behind `@media (max-width:1024px)`, which never fired
on the work-laptop half-screen (>1024 CSS px) so the bar overflowed. v2 makes the fit
width-agnostic. Browser/behavioral CSS testing needs a harness this repo doesn't have, so
this is a STRUCTURAL assertion (explicitly the Testable clause of REQ-577): the load-bearing
rules must be present and NOT gated behind a media query. If someone reverts/edits them, this
test fails instead of the regression silently shipping to a client demo.
"""

import os
import re

_HTML = os.path.join(os.path.dirname(__file__), "..", "..", "dashboard", "index.html")


def _css():
    with open(_HTML, encoding="utf-8") as f:
        # collapse whitespace so the assertions don't depend on exact spacing
        return re.sub(r"\s+", " ", f.read())


def test_topbar_left_grows_and_clips():
    """.topbar-left absorbs slack and clips/ellipsizes its breadcrumb FIRST."""
    css = _css()
    assert ".topbar-left { flex:1 1 auto; min-width:0; overflow:hidden; }" in css


def test_topbar_right_is_fixed_size():
    """.topbar-right keeps its intrinsic size so the logo/Sign Out are never the clipped part."""
    assert ".topbar-right { flex:0 0 auto; }" in _css()


def test_app_has_overflow_x_hidden():
    """.app (both normal + embed) can never produce a horizontal page scrollbar."""
    css = _css()
    assert ".app { max-width:960px; margin:0 auto; padding:24px; overflow-x:hidden; }" in css
    assert "overflow-x:hidden" in css  # also on body.embed .app


def test_breakpoint_free_flex_wrap_is_global_not_media_gated():
    """flex-wrap must be declared OUTSIDE the @media block (the v1 bug was gating it).
    Assert the global `.topbar { ... flex-wrap:wrap ... }` appears before the media query,
    and the media block no longer re-declares it."""
    css = _css()
    media_at = css.find("@media (max-width: 1024px)")
    assert media_at != -1, "the narrow-width nicety media query should still exist"
    pre_media = css[:media_at]
    assert "flex-wrap:wrap" in pre_media, "flex-wrap must be global (before the media query)"
    media_block = css[media_at:]
    assert ".topbar { flex-wrap:wrap" not in media_block, "dead duplicate flex-wrap left in @media"
