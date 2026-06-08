"""REQ-577 v2 — structural guard for the BREAKPOINT-FREE topbar CSS.

The v1 fix gated the topbar shrink behind `@media (max-width:1024px)`, which never fired
on the work-laptop half-screen (>1024 CSS px) so the bar overflowed. v2 makes the fit
width-agnostic. Browser/behavioral CSS testing needs a harness this repo doesn't have, so
this is a STRUCTURAL assertion (explicitly the Testable clause of REQ-577): the load-bearing
rules must be present and NOT gated behind a media query. If someone reverts/edits them, this
test fails instead of the regression silently shipping to a client demo.

Assertions use whitespace-tolerant regexes (`flex : 1 1 auto`, `flex:1 1 auto`, etc. all
match) so a harmless reformat doesn't false-fail AND a re-introduced rule with different
spacing can't false-PASS the negative guard.
"""

import os
import re

_HTML = os.path.join(os.path.dirname(__file__), "..", "..", "dashboard", "index.html")


def _css():
    with open(_HTML, encoding="utf-8") as f:
        return f.read()


def _decl(prop, value):
    """Regex for a single `prop: value` declaration, tolerant of spacing around : and
    between multi-token values (e.g. '1 1 auto')."""
    val = r"\s+".join(re.escape(tok) for tok in value.split())
    return re.compile(rf"{re.escape(prop)}\s*:\s*{val}")


def _rule_body(css, selector):
    """Return the body of the FIRST `selector { ... }` block, or None. `\\s*\\{` after the
    escaped selector means `.topbar` matches `.topbar {` but NOT `.topbar-left {`."""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", css)
    return m.group(1) if m else None


def _media_block(css):
    """Extract the body of the `@media (max-width: 1024px) { ... }` block by brace-matching
    (it contains nested rules, so a non-greedy `[^}]*` would stop at the first nested `}`)."""
    at = css.find("@media (max-width: 1024px)")
    if at == -1:
        return None
    brace = css.find("{", at)
    depth = 0
    for i in range(brace, len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[brace + 1:i]
    return css[brace + 1:]


def test_topbar_left_grows_and_clips():
    """.topbar-left absorbs slack and clips/ellipsizes its breadcrumb FIRST."""
    body = _rule_body(_css(), ".topbar-left")
    assert body is not None, ".topbar-left rule missing"
    assert _decl("flex", "1 1 auto").search(body), ".topbar-left must be flex:1 1 auto"
    assert _decl("min-width", "0").search(body), ".topbar-left must have min-width:0"
    assert _decl("overflow", "hidden").search(body), ".topbar-left must have overflow:hidden"


def test_topbar_right_is_fixed_size():
    """.topbar-right keeps its intrinsic size so the logo/Sign Out are never the clipped part."""
    body = _rule_body(_css(), ".topbar-right")
    assert body is not None, ".topbar-right rule missing"
    assert _decl("flex", "0 0 auto").search(body), ".topbar-right must be flex:0 0 auto"


def test_app_has_overflow_x_hidden():
    """.app (both normal + embed) can never produce a horizontal page scrollbar."""
    body = _rule_body(_css(), ".app")
    assert body is not None and _decl("overflow-x", "hidden").search(body), \
        ".app must have overflow-x:hidden"
    # body.embed .app must also carry it
    embed = _rule_body(_css(), "body.embed .app")
    assert embed is not None and _decl("overflow-x", "hidden").search(embed), \
        "body.embed .app must have overflow-x:hidden"


def test_breakpoint_free_flex_wrap_is_global_not_media_gated():
    """flex-wrap on .topbar must be declared in the GLOBAL scope (the v1 bug gated it behind
    @media). The negative guard checks only `.topbar` rules INSIDE the brace-matched @media
    block — not the whole file tail (which legitimately contains `.step-item { flex-wrap }`).
    Whitespace-tolerant so `flex-wrap: wrap` (with a space) can't slip through."""
    css = _css()
    flex_wrap = _decl("flex-wrap", "wrap")
    global_topbar = _rule_body(css, ".topbar")  # first .topbar block = the global one
    assert global_topbar is not None, "global .topbar rule missing"
    assert flex_wrap.search(global_topbar), "global .topbar must declare flex-wrap (breakpoint-free)"
    media = _media_block(css)
    assert media is not None, "the narrow-width nicety media query should still exist"
    for m in re.finditer(r"\.topbar\s*\{([^}]*)\}", media):
        assert not flex_wrap.search(m.group(1)), "dead duplicate .topbar flex-wrap left inside @media"
