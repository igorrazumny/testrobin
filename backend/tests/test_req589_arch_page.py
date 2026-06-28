"""REQ-589: structural guards for the TestRobin architecture page.

Static, dependency-free assertions on the served files (dashboard/architecture/).
They lock the invariants from REQ-589's 2026-06-28 enhancement so a later edit
can't silently regress the layout:
  - a HIGH-LEVEL overview diagram sits ABOVE the hero cards,
  - a DETAILED topology diagram sits INSIDE the reveal (and scrolls),
  - the page uses the canonical 9robots ONE-column layout (--max:1120, text max-width:none),
  - no internal identifiers (AWS account / ALB DNS) leak into the public page,
  - no unresolved design-tool templating / fonts remain.
"""
from pathlib import Path

_ARCH = Path(__file__).resolve().parents[2] / "dashboard" / "architecture"
_HTML = (_ARCH / "index.html").read_text(encoding="utf-8")
_CSS = (_ARCH / "styles.css").read_text(encoding="utf-8")


def test_both_diagrams_present():
    assert "arch-diagram--overview" in _HTML
    assert "arch-diagram--detail" in _HTML


def test_overview_is_above_the_cards():
    overview = _HTML.index("arch-diagram--overview")
    cards = _HTML.index('class="pd-cards"')
    assert overview < cards, "overview diagram must render above the hero cards"


def test_detail_is_inside_the_reveal_and_scrolls():
    reveal = _HTML.index("pd-hidden-until-reveal")
    detail = _HTML.index("arch-diagram--detail")
    assert detail > reveal, "detailed diagram must live inside the reveal block"
    assert "arch-scroll" in _HTML, "detailed diagram must be wrapped for horizontal scroll"


def test_one_column_9robots_standard():
    # canonical 9robots: 1120 container + page text max-width:none (not the old 1320/800-880)
    assert "--max:1120px" in _CSS
    assert "--max:1320px" not in _CSS
    assert "max-width:none" in _CSS
    assert ".pd-eyebrow" in _CSS


def test_no_unresolved_design_tool_artifacts():
    assert "{{" not in _HTML, "unresolved DCLogic templating leaked from the design export"
    assert "var(--font-sans)" not in _HTML, "design-system font var must be replaced with Lato"


def test_no_internal_identifiers_leak():
    low = _HTML.lower()
    assert "123456789012" not in _HTML, "AWS account id must never appear on the public page"
    assert ".elb.amazonaws.com" not in low, "ALB DNS name must never appear on the public page"


def test_diagram_markers_unique_and_lato():
    for marker in ("mh-blue", "mh-teal", "md-blue", "md-grey"):
        assert f'marker id="{marker}"' in _HTML
    assert "'Lato',sans-serif" in _HTML
