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

_DIV_TAG_RE = re.compile(r"<div\b|</div>")


def _balanced_div(html, start):
    """Extract from a '<div' open tag at `start` through its matching '</div>'.

    The detail diagram (REQ-589 vertical-flow redesign) is plain nested HTML, not a single
    <svg>...</svg> — naive index-to-next-closing-tag scoping picks up the first inner icon's
    closing tag instead of the whole block, so element-scoped assertions need real tag balancing.
    """
    depth = 0
    for m in _DIV_TAG_RE.finditer(html, start):
        depth += 1 if m.group(0) == "<div" else -1
        if depth == 0:
            return html[start:m.end()]
    raise AssertionError(f"unbalanced <div> while scanning from index {start}")


def _detail_block():
    start = _HTML.rfind("<div", 0, _HTML.index("arch-diagram--detail"))
    block = _balanced_div(_HTML, start)
    # Sanity guard: the regex-based scoper has no real HTML parser behind it —
    # if a future edit ever makes it mis-scope (e.g. an unbalanced <div> in a comment or string),
    # fail loudly here instead of every scoped assertion silently passing on a near-empty slice.
    assert len(block) > 2000, f"_detail_block() looks mis-scoped (only {len(block)} chars)"
    return block


def test_both_diagrams_present():
    assert "arch-diagram--overview" in _HTML
    assert "arch-diagram--detail" in _HTML


def test_overview_is_above_the_cards():
    overview = _HTML.index("arch-diagram--overview")
    cards = _HTML.index('class="pd-cards"')
    assert overview < cards, "overview diagram must render above the hero cards"


def test_detail_is_inside_the_reveal_and_has_no_legacy_scroll_wrapper():
    # This name used to claim "fits without scroll" — that was never actually
    # verified against a rendered narrow viewport (it only checked the old .arch-scroll class is
    # gone). Empirically (Playwright, 375px viewport) the fixed-width desktop rows DO overflow —
    # mitigated via overflow-x:auto on .arch-diagram--detail itself (styles.css), which contains
    # the scroll to the diagram instead of breaking the whole page. This test only locks in that
    # the diagram still lives inside the reveal block and the OLD wrapper-class scroll mechanism
    # hasn't regressed; it does not assert anything about rendered/responsive behavior.
    reveal = _HTML.index("pd-hidden-until-reveal")
    detail = _HTML.index("arch-diagram--detail")
    assert detail > reveal, "detailed diagram must live inside the reveal block"
    assert "arch-scroll" not in _HTML, (
        "detail diagram is a vertical-flow layout (REQ-589 redesign) — it must not regress "
        "back to the old separate .arch-scroll wrapper class"
    )


def test_one_column_9robots_standard():
    # canonical 9robots: 1120 container + page text max-width:none (not the old 1320/800-880)
    assert "--max:1120px" in _CSS
    assert "--max:1320px" not in _CSS
    assert "max-width:none" in _CSS
    assert ".pd-eyebrow" in _CSS


def test_detail_diagram_has_mobile_overflow_guard():
    # Empirically verified (Playwright, 375px viewport) that without this,
    # the desktop-fixed-width row layout overflows the page by 245px. Cheap regression guard —
    # can't verify rendering, but catches the rule being deleted outright. Whitespace-tolerant
    # so a CSS formatter adding spaces/newlines doesn't break the test.
    assert re.search(r"\.arch-diagram--detail\s*\{[^}]*overflow-x\s*:\s*auto", _CSS), \
        "mobile-overflow containment rule must not be removed from the detail diagram wrapper"
    # 2026-07-01 (edge-stack integration): the redesigned detail uses uniform FIXED-height (28px)
    # single-line boxes — below the 1070px design width (2026-07-02 font scale-up) the grid compresses and nowrap sublabels
    # wrap OUT of the fixed-height boxes (text spills over box borders; verified empirically at a
    # 700px viewport). The min-width pin keeps the composition at design width so narrow viewports
    # fall back to the contained scroll above instead of a spilling squeeze.
    assert re.search(r"\.arch-diagram--detail\s*>\s*div\s*\{[^}]*min-width\s*:\s*1070px", _CSS), \
        "the detail composition's design-width pin (min-width:1070px) must not be removed"


def test_keyboard_focus_parity_css_present():
    # Empirically verified (Playwright) that :focus-visible makes the ColdVault
    # link show the same orange-border/hover-button affordance keyboard users get that mouse users
    # get on :hover — but nothing locked that in. Whitespace-tolerant string guard against the
    # :focus-visible rules being deleted (can't verify computed style/rendering from a test file).
    assert ":focus-visible" in _CSS, "keyboard-focus parity rules must not be removed"
    for selector in ("a.cv-link:focus-visible", "a.cv-link-html:focus-visible"):
        assert selector in _CSS, f"missing :focus-visible rule for {selector}"


def test_detail_cta_text_never_changes_size_or_position_on_hover():
    # 2026-07-01: the ORIGINAL hover treatment cross-faded between two separate text
    # elements (the default CTA + a differently-sized/positioned button label), so the text
    # visibly shifted/resized on hover instead of staying put. Fixed by using ONE text element
    # (.cv-cta-html) whose color transitions, with a ::before pseudo-element supplying the
    # button background — the standalone .cv-hover-btn-html duplicate text node must stay gone.
    assert "cv-hover-btn-html" not in _HTML, "the detail box must not regress to a second, separately-sized/positioned hover-button text element"
    assert _HTML.count('class="cv-cta-html"') == 1, "exactly one cv-cta-html text element (no duplicate hover label)"


def test_detail_cta_hover_color_overrides_inline_style():
    # 2026-07-01: a real bug, not just style — .cv-cta-html carries an inline
    # style="...color:#7a818c..." (from the verbatim design export). A class-based
    # `color:#fff` hover rule WITHOUT !important loses to that inline style (HTML inline
    # styles outrank non-!important external rules), so the button rendered with invisible
    # gray-on-orange text. Caught visually via a 3x-zoomed Playwright screenshot — a plain
    # computed-style check wouldn't have shown WHY it looked wrong, only that it was gray.
    assert 'style="font-size:14px;font-weight:700;color:#7a818c' in _HTML, \
        "expected the verbatim export's inline color style on cv-cta-html (if this changed, re-check whether !important is still needed)"
    assert "cv-cta-html{color:#fff!important}" in _CSS.replace(" ", ""), \
        "the hover/focus color override must use !important to beat the inline style"
    # The button's background itself (the ::before pseudo-element) had no coverage —
    # only its color counterpart did. A silent deletion of this rule would leave the hover
    # state with white-on-white (invisible) text and no visual affordance at all.
    assert ".cv-cta-html::before{" in _CSS.replace(" ", ""), \
        "the detail box's hover button background (::before) must not be removed"


def test_overview_cta_text_never_changes_size_or_position_on_hover():
    # Parity with the detail-box guard above: the overview SVG had the SAME bug (two separate
    # <text> nodes — a default .cv-cta + a smaller/differently-positioned one inside
    # .cv-hover-btn). Fixed the same way — one <text>, a sibling <rect> for the button
    # background. Lock in that .cv-hover-btn never grows a <text> child again.
    m = re.search(r'<g class="cv-hover-btn">(.*?)</g>', _HTML, re.DOTALL)
    assert m, "cv-hover-btn group must exist on the overview diagram"
    assert "<text" not in m.group(1), \
        "cv-hover-btn must stay rect-only — a <text> here would reintroduce the cross-fade/resize bug"
    assert _HTML.count('class="cv-cta"') == 1, "exactly one cv-cta text element on the overview (no duplicate hover label)"
    # Unlike the detail box, the overview text's color comes from an SVG presentation attribute
    # (fill="..."), which any CSS rule already beats without !important — no inline-style-
    # precedence workaround needed here, just the plain transition.
    assert ".cv-cta{fill:#fff}" in _CSS.replace(" ", ""), \
        "the overview's hover/focus fill-to-white rule must not be removed"
    # The "must stay rect-only" check above doesn't catch the button being moved AFTER
    # .cv-cta in source order (SVG paint order) — only that it isn't nested inside it. Enforce
    # the HTML comment's own warning directly: the index check the comment exists to prevent.
    assert _HTML.index('class="cv-hover-btn"') < _HTML.index('class="cv-cta"'), \
        "cv-hover-btn must stay BEFORE cv-cta in source order or it paints on top, hiding the text"


def test_coldvault_box_hover_matches_hero_card_treatment():
    # 2026-07-01: the ColdVault box's highlighted/hover state should match the hero cards'
    # exact treatment — same lift (translateY(-2px)) + soft shadow. On BORDER WEIGHT specifically,
    # The requirement (after the first fix was seen live) is narrower than "don't change width on
    # hover": the DEFAULT states need not match (different element types), but on
    # HOVER both should read as "this is clickable" with the SAME apparent thickness. The overview
    # SVG scales to fill its container (viewBox width 800, rendered wider at desktop widths), so
    # its default stroke-width="1.2" (SVG units) renders as MORE than 1.2px actual — already
    # thicker than the hero card's exact 1px CSS border BEFORE any hover interaction. The first
    # fix (stop bumping 1.2->1.6 on hover) was necessary but insufficient. A second fix (a fixed
    # SVG-unit stroke-width calibrated to the current scale factor) worked but was fragile:
    # a narrower viewport scales the SVG down, thinning any fixed SVG-unit
    # stroke-width proportionally, so the "match" would only hold at the exact scale it was tuned
    # for. Fixed properly with `vector-effect:non-scaling-stroke` + `stroke-width:1` — this makes
    # stroke-width mean literal device pixels regardless of the SVG's own scale, verified to render
    # exactly 1px at three very different viewport widths (1280/700/400px, scale factors
    # 1.34/0.835/0.46) via computed style, not just at the one viewport it was eyeballed on.
    css = _CSS.replace(" ", "").replace("\n", "")
    assert "stroke-width:1.6" not in css, \
        "the overview's hover border must not use the old, removed thicker-bump value"
    assert ".cv-box{stroke:var(--orange);stroke-width:1;vector-effect:non-scaling-stroke}" in css, \
        "hover/focus must change the overview border to orange AND use non-scaling-stroke so it renders at an exact 1px on any viewport, matching the hero card"
    assert "transform-box:fill-box" in css, \
        "the overview's <a> needs transform-box:fill-box or translateY() shifts relative to the whole SVG viewport, not the box itself"
    assert "translateY(-2px)" in css, "the ColdVault box must lift on hover, matching the hero card treatment"
    # The exact-value check must not have a generic-pattern OR-fallback — a fallback that
    # matches on ANY filter:drop-shadow (regardless of values) defeats the point of pinning them.
    assert "filter:drop-shadow(06px20pxrgba(0,0,0,.06))" in css, \
        "the overview box needs the SAME shadow values as the hero card (SVG-appropriate filter:drop-shadow, not box-shadow)"
    # A bare substring check for the shadow value is a false-positive risk — the EXACT same
    # string also appears in .pd-card:hover (by design, both intentionally use the hero card's
    # values). Scope the check to the detail box's own selector block specifically, so deleting
    # .cv-link-html's rule (while leaving .pd-card's untouched) actually fails this test.
    detail_hover_block = re.search(
        r'\.arch-diagram--detaila\.cv-link-html:hover,\.arch-diagram--detaila\.cv-link-html:focus-visible\{[^}]*\}',
        css,
    )
    assert detail_hover_block, "the detail box's combined :hover/:focus-visible rule must exist"
    assert "box-shadow:06px20pxrgba(0,0,0,.06)" in detail_hover_block.group(0), \
        "the detail box's OWN hover shadow must match the hero card's exact shadow values"
    assert "border-color:var(--orange)!important" in detail_hover_block.group(0), \
        "the detail box's hover border-color change must not be lost alongside the new lift/shadow rules"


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
    # may EVER appear as a DIAGRAM node. Scope the badge/node checks to the detailed-topology block.
    assert 'id="planned"' not in _HTML, "the planned-nodes SVG group must not be reintroduced into the diagram"
    detail = _detail_block()
    assert "PLANNED" not in detail, "no PLANNED badge may appear inside the detail diagram"
    assert "Demo target" not in detail and "Multi-model" not in detail, "no planned/roadmap node may appear in the diagram"


def test_detail_wrapper_is_not_role_img():
    # The detail diagram is HTML containing a real, focusable <a> (the ColdVault
    # link) — role="img" on its wrapper is invalid here (ARIA/WCAG: role=img implies the whole
    # subtree is non-interactive content, conflicting with a live link inside it). role="group"
    # keeps the same aria-label naming without that conflict. The overview wrapper legitimately
    # keeps role="img" — it wraps a single decorative <svg>, not interactive HTML.
    assert 'class="arch-diagram arch-diagram--detail" role="group"' in _HTML, \
        "detail wrapper must use role=group, not role=img (it contains a live link)"


def test_coldvault_detail_link_not_a_nameless_tab_stop():
    # An earlier fix wrapped the whole detail content in aria-hidden="true" to
    # stop duplicate node-label announcements — but that also hid the live ColdVault <a>, making
    # it a focusable-but-unnamed (nameless) tab stop, a hard WCAG violation. No ANCESTOR of the
    # link between the diagram wrapper and the link itself may be aria-hidden. Implementation
    # note (2026-07-01): a plain "no aria-hidden anywhere before the link" scan is too coarse now
    # that earlier sibling zones legitimately carry aria-hidden decorative lock icons (CloudFront,
    # ALB) — walk the actual open-<div> stack instead and check only real ancestors.
    detail = _detail_block()
    link_at = detail.index('<a class="cv-link-html"')
    stack = []
    for m in re.finditer(r'<div\b[^>]*>|</div>', detail[:link_at]):
        if m.group(0) == '</div>':
            # Fail with a clear assertion, not an IndexError, if the HTML
            # ever becomes unbalanced (e.g. a commented-out or stray </div>).
            assert stack, "unbalanced </div> before the ColdVault link — detail block is malformed"
            stack.pop()
        else:
            stack.append(m.group(0))
    assert stack, "the ColdVault link should sit inside at least one open <div>"
    for tag in stack:
        assert 'aria-hidden="true"' not in tag, \
            f"no ancestor of the live ColdVault link may be aria-hidden, found: {tag[:120]}"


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


def test_hero_cards_map_to_real_sections():
    # REQ-589 (2026-06-29): consolidated to TWO hero cards; REQ-064 clause 8, as amended
    # 2026-11-04, adds a third that opens "AI agents: MCP and A2A" and spans the row.
    # Each card must link to a real reveal section (guards the progressive-disclosure anchors).
    targets = re.findall(r'class="pd-card(?: pd-card--wide)?" data-target="([a-z-]+)"', _HTML)
    assert targets == ["grounding", "execution", "agents"], f"unexpected hero cards: {targets}"
    cards = re.findall(r'class="pd-card(?:"| )', _HTML)  # a card's own class, not pd-cards / pd-card-*
    assert len(cards) == len(targets), "every hero card must be matched above"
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
    # The detail topology must show the real AWS front door (REQ-574 edge stack, 2026-07-01
    # design integration): Route 53 -> CloudFront [WAF + Shield] -> ALB -> Fargate.
    # Single-line real-product-name labels per the locked content plan ("ALB", not the
    # spelled-out name — the 3-per-row grid has no room for it on one line).
    detail = _detail_block()
    for needle in ("AWS edge", "Route 53", "CloudFront", "AWS WAF", "AWS Shield", "ALB"):
        assert needle in detail, f"detail diagram must show the AWS edge node: {needle}"
    # ingress must be AWS, never a GCP/anycast front
    assert "anycast" not in detail.lower(), "ingress must be the AWS ALB, not a GCP anycast front"


# The lock glyph's exact SVG path — a deliberate tripwire for the verbatim design export
# (a change here means the export was mangled or regenerated); named so a failure diagnoses itself.
_LOCK_GLYPH_PATH = '<path d="M2.5 7 V4 a4.5 4.5 0 0 1 9 0 V7"'


def test_detail_diagram_shows_build_ops_and_tls_locks():
    # REQ-574 depiction (2026-07-01): the Build & Ops zone (ECR / IAM / CloudWatch) is drawn as
    # normal architecture boxes inside the TestRobin container — identical treatment to every
    # other component, no planned/target markers (that invariant is enforced page-wide by
    # test_no_planned_nodes). The two TLS-termination points (CloudFront, ALB) carry the same
    # small lock glyph the ColdVault box uses — 3 lock paths total in the detail block.
    detail = _detail_block()
    for needle in ("Build &amp; Ops", "ECR", "IAM", "CloudWatch"):
        assert needle in detail, f"detail diagram must show the Build &amp; Ops node: {needle}"
    locks = detail.count(_LOCK_GLYPH_PATH)
    assert locks == 3, f"expected 3 lock glyphs in the detail block (CloudFront, ALB, ColdVault), found {locks}"
    # Every lock glyph must stay aria-hidden (decorative) — a future
    # verbatim export re-strips attributes (the documented re-export-reverts trap), and losing
    # this one silently re-adds screen-reader noise with no visual symptom.
    for m in re.finditer(re.escape(_LOCK_GLYPH_PATH), detail):
        svg_start = detail.rfind('<svg', 0, m.start())
        svg_tag = detail[svg_start:detail.index('>', svg_start) + 1]
        assert 'aria-hidden="true"' in svg_tag, \
            f"lock glyph <svg> must be aria-hidden (decorative): {svg_tag[:100]}"
    # The 5 edge boxes flow in a 3-per-row grid (REQ-574's stated structure);
    # without this, dropping the grid rule would stack them vertically while every other test
    # still passes. Scope to the AWS-edge zone (client zone + Build & Ops use the same 3-col
    # grid legitimately — this asserts the EDGE zone's own grid specifically). The slice marker
    # is the zone-label markup ("AWS edge <span"), NOT the bare string "AWS edge" — that first
    # occurs inside the wrapper's aria-label, which would slide the slice back to the diagram
    # start and let the CLIENT zone's identical grid rule satisfy the assertion (a real
    # false-confidence bug, found on 2026-07-02).
    edge_zone = detail[detail.index("AWS edge <span"):detail.index(">TestRobin<")]
    assert "grid-template-columns:repeat(3,1fr)" in edge_zone, \
        "the AWS edge zone must keep its 3-per-row grid (5 boxes as 3+2)"


def _overview_svg():
    """The overview diagram — the one big diagram rendered as a single raw <svg> (the
    design export, taller since REQ-064 added the agents' ways in, so it is found by its wrapper,
    not by its viewBox). The detail diagram is plain HTML, not SVG."""
    start = _HTML.index('<svg', _HTML.index('arch-diagram--overview'))
    end = _HTML.index('</svg>', start) + len('</svg>')
    return _HTML[start:end]


def _strip_class_and_style(html):
    html = re.sub(r"<!--.*?-->", "", html, flags=re.DOTALL)
    return re.sub(r'\b(?:class|style)="[^"]*"', "", html)


def test_static_diagram_has_no_hover_artifact():
    # Both diagrams have an intentional, named hover-button feature on the ColdVault box
    # (cv-hover-btn / cv-hover-btn-html — 2026-06-30: box is gray by default, an orange
    # "View architecture" button appears on hover). This guard is about leftover design-tool
    # INSTRUCTIONAL TEXT ("hover for details" etc) actually visible to a user — not CSS class
    # names, inline styles, or developer HTML comments (e.g. the 2026-07-01 paint-order note)
    # that happen to mention "hover" — strip all three before checking.
    # Checked on BOTH diagrams: the detail block is a verbatim design export too, equally
    # susceptible to leftover design-tool artifact text.
    overview = _strip_class_and_style(_overview_svg())
    assert "hover" not in overview.lower(), "static overview SVG must not contain visible hover-instruction text"
    detail = _strip_class_and_style(_detail_block())
    assert "hover" not in detail.lower(), "static detail diagram must not contain visible hover-instruction text"


def test_diagrams_have_descriptive_aria_labels():
    # The wrappers carry the accessible name (specific descriptive prefixes); the overview's inner
    # SVG is decorative. The detail diagram is plain HTML (no inner SVG) — its wrapper aria-label
    # is its only accessible name.
    assert 'aria-label="Overview pipeline:' in _HTML, "overview wrapper needs its descriptive aria-label"
    assert 'aria-label="Detailed topology: public traffic enters the AWS edge' in _HTML, \
        "detail wrapper needs a descriptive aria-label naming the AWS ingress"
    # The VISUAL box says "ALB" (single-line label), so the spelled-out name
    # lives only in this aria-label — guard it there, or screen-reader users lose the expansion
    # if a future edit mangles the label.
    label = re.search(r'aria-label="Detailed topology:[^"]*"', _HTML).group(0)
    assert "application load balancer" in label.lower(), \
        "the wrapper aria-label must spell out 'application load balancer' (the box shows only 'ALB')"
    assert _HTML.count('aria-hidden="true" focusable="false"') == 1, (
        "the overview SVG must be the sole decorative <svg> on the page "
        "(detail diagram is no longer SVG-based)"
    )


def test_noindex_retained():
    low = _HTML.lower()
    assert 'name="robots"' in low and "noindex" in low, "page must stay noindex until approved (criterion 5)"


def test_title_is_architecture_testrobin():
    # REQ-589 (2026-06-29): the browser tab title.
    assert "<title>Architecture - TestRobin</title>" in _HTML, "page <title> must be 'Architecture - TestRobin'"


def test_no_svg_arrow_markers():
    # The overview is the verbatim design export — plain no-arrowhead lines, so its old
    # mh-* markers are gone. The detail diagram (REQ-589 vertical-flow redesign) is plain HTML,
    # not SVG, so it never had md-* markers either — lock that it doesn't regress back to SVG.
    for marker in ("mh-blue", "mh-teal", "md-blue", "md-grey"):
        assert _HTML.count(f'id="{marker}"') == 0, f"SVG arrow marker must not be present: {marker}"
    assert "'Lato',sans-serif" in _HTML
