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
import re
from pathlib import Path

_ARCH = Path(__file__).resolve().parents[2] / "dashboard" / "architecture"
_HTML = (_ARCH / "index.html").read_text(encoding="utf-8")
_CSS = (_ARCH / "styles.css").read_text(encoding="utf-8")

# The ColdVault box's <a> block, extracted by its href (NOT positionally) so element-scoped
# assertions stay correct even if other links are added elsewhere on the page.
_CV_LINK_RE = re.compile(
    r'<a\b[^>]*href="https://architecture\.coldvault\.ai"[^>]*>.*?</a>', re.DOTALL
)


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
    forbidden = (
        "123456789012",          # AWS account id
        ".elb.amazonaws.com",    # ALB DNS name
        "arn:aws:",              # any AWS ARN
        "google_cloud_project",  # GCP project env var
        "example-gcp-project",  # a GCP project id
        ".run.app",              # Cloud Run internal URL
    )
    for needle in forbidden:
        assert needle not in low, f"internal identifier must never reach the public page: {needle}"


def test_no_planned_nodes_in_diagram():
    # The Roadmap section was removed from the page (2026-06-29); regardless, no planned/roadmap item
    # may EVER appear as a DIAGRAM node. Scope the badge/node checks to the detailed-topology SVG.
    assert 'id="planned"' not in _HTML, "the planned-nodes SVG group must not be reintroduced into the diagram"
    start = _HTML.index("arch-diagram--detail")
    detail_svg = _HTML[start:_HTML.index("</svg>", start) + len("</svg>")]
    assert "PLANNED" not in detail_svg, "no PLANNED badge may appear inside the detail diagram SVG"
    assert "Demo target" not in detail_svg and "Multi-model" not in detail_svg, "no planned/roadmap node may appear in the diagram"


def test_aws_only_no_gcp_or_dual_cloud_claim():
    # TestRobin's OWN hosting is AWS-only (REQ-587): the page must not present TestRobin as GCP/dual-cloud.
    # REQ-589 (2026-06-29): the linked ColdVault box honestly names ColdVault's platform ("on Google
    # Cloud Platform") — that describes ColdVault (the external inference dependency), NOT TestRobin's hosting.
    low = _HTML.lower()
    assert not re.search(r"\bgcp\b", low), "AWS-only (REQ-587): no GCP abbreviation for TestRobin"
    for needle in ("cloud run", "dual-cloud", "two clouds", "warm backup"):
        assert needle not in low, f"AWS-only (REQ-587): the page must not claim '{needle}'"
    assert "on aws platform" in low or "on aws" in low, "TestRobin must be shown hosted on AWS"
    # 'Google Cloud Platform' is allowed ONLY inside the linked ColdVault box (ColdVault's own platform).
    m = _CV_LINK_RE.search(_HTML)
    assert m, "the ColdVault box must be a single <a> link to architecture.coldvault.ai"
    assert "google cloud platform" in m.group(0).lower(), "the ColdVault box must name its own platform (GCP)"
    # everywhere ELSE — page minus the ColdVault <a> block, minus aria-labels (which describe the diagram
    # incl. ColdVault) — must be GCP-free, so a future edit can't silently host TestRobin on Google Cloud.
    rest = re.sub(r'aria-label="[^"]*"', "", _HTML[:m.start()] + _HTML[m.end():]).lower()
    assert "google cloud" not in rest, "GCP must appear only in the ColdVault box, never for TestRobin"


def test_coldvault_box_is_linked():
    # REQ-589: the ColdVault box is the clip-point — hyperlinked to its own architecture page, with
    # external-link hygiene anchored ON that link (element-scoped, not a global page check).
    m = _CV_LINK_RE.search(_HTML)
    assert m, "ColdVault box must be a single <a> link to architecture.coldvault.ai"
    block = m.group(0)
    assert 'target="_blank"' in block, "ColdVault link must open in a new tab"
    assert 'rel="noopener noreferrer"' in block, "ColdVault link needs rel=noopener noreferrer (tabnabbing hygiene)"


def test_two_hero_cards_map_to_real_sections():
    # REQ-589 (2026-06-29): consolidated to exactly TWO hero cards; each must link to a real
    # reveal section (guards the progressive-disclosure anchors against the 4->2 consolidation).
    targets = re.findall(r'class="pd-card" data-target="([a-z-]+)"', _HTML)
    assert len(targets) == 2, f"expected exactly 2 hero cards, found {len(targets)}: {targets}"
    ids = set(re.findall(r'<section class="pd-section" id="([a-z-]+)"', _HTML))
    for t in targets:
        assert t in ids, f"hero card data-target '{t}' has no matching reveal section (broken anchor)"
    # the two removed cards AND their reveal sections must be gone (no orphans)
    for gone in ("intelligence", "evidence"):
        assert f'data-target="{gone}"' not in _HTML, f"removed card '{gone}' still present"
        assert f'id="{gone}"' not in _HTML, f"orphan reveal section '{gone}' still present"


def test_launch_cta_present_and_styled():
    # REQ-589: a 'Launch TestRobin' button (ColdVault-style) replaces the old live-view note.
    m = re.search(r'<a class="button"[^>]*>\s*Launch TestRobin[^<]*</a>', _HTML)
    assert m, "Launch TestRobin button (a.button) missing"
    block = m.group(0)
    assert 'href="https://testrobin.ai"' in block, "Launch button must point at testrobin.ai"
    assert 'rel="noopener noreferrer"' in block, "Launch button needs rel=noopener"
    assert "a.button{" in _CSS, "the .button class must exist in styles.css so the CTA is styled"


def test_detail_diagram_shows_aws_edge_ingress():
    # The detail topology must show the real AWS front door: Route 53 -> Application LB -> Fargate.
    start = _HTML.index("arch-diagram--detail")
    detail_svg = _HTML[start:_HTML.index("</svg>", start) + len("</svg>")]
    for needle in ("AWS EDGE", "Route 53", "Application LB"):
        assert needle in detail_svg, f"detail diagram must show the AWS ingress node: {needle}"
    # ingress must be AWS, never a GCP/anycast front
    assert "anycast" not in detail_svg.lower(), "ingress must be the AWS ALB, not a GCP anycast front"


def _diagram_svgs():
    """The two big diagram SVG blocks (overview + detail), scoped by their viewBox."""
    blocks = []
    for vb in ('0 8 800 248', '0 -112 1080 800'):
        i = _HTML.index('viewBox="' + vb + '"')
        start = _HTML.rfind('<svg', 0, i)
        end = _HTML.index('</svg>', i) + len('</svg>')
        blocks.append(_HTML[start:end])
    return blocks


def test_static_diagram_has_no_hover_artifact():
    # The diagrams are static (design-tool interactivity stripped) — no legend/label may reference hover.
    for svg in _diagram_svgs():
        assert "hover" not in svg.lower(), "static diagram SVG must not reference hover (interactivity converted to static)"


def test_diagrams_have_descriptive_aria_labels():
    # The wrappers carry the accessible name (specific descriptive prefixes); the inner SVGs are decorative.
    assert 'aria-label="Overview pipeline:' in _HTML, "overview wrapper needs its descriptive aria-label"
    assert 'aria-label="Detailed topology: public traffic enters the AWS edge' in _HTML, \
        "detail wrapper needs a descriptive aria-label naming the AWS ingress"
    # both big diagram SVGs must be decorative so the wrapper label is the single accessible name
    assert _HTML.count('aria-hidden="true" focusable="false"') >= 2, "both diagram SVGs must be aria-hidden (decorative)"


def test_noindex_retained():
    low = _HTML.lower()
    assert 'name="robots"' in low and "noindex" in low, "page must stay noindex until approved (criterion 5)"


def test_title_is_architecture_testrobin():
    # REQ-589 (2026-06-29): the browser tab title.
    assert "<title>Architecture - TestRobin</title>" in _HTML, "page <title> must be 'Architecture - TestRobin'"


def test_diagram_markers_unique_and_lato():
    # The overview is the verbatim design export — plain no-arrowhead lines, so its old
    # mh-* markers are gone. The detail diagram keeps its md-* markers, each defined exactly once.
    for marker in ("md-blue", "md-grey"):
        assert _HTML.count(f'id="{marker}"') == 1, f"marker id must be defined exactly once: {marker}"
    assert _HTML.count('id="mh-blue"') == 0 and _HTML.count('id="mh-teal"') == 0, \
        "old overview arrowhead markers are gone (overview replaced by the verbatim export)"
    assert "'Lato',sans-serif" in _HTML
