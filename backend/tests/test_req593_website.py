"""REQ-593: structural guards for the TestRobin product website (website/).

Source-level, dependency-free assertions (no npm build needed) locking the
requirement's testable criteria: four surfaces, login to the app subdomain,
form-only contact on the shared mail function with no email address anywhere,
indexable metadata, and the architecture copy's origin-shift + self-hosted-font
fixes. The deploy script's live verification covers the served behavior; its
refusal of a build that names 9robots is run here on a fake build, with a stub
in place of the aws CLI.
"""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

_W = Path(__file__).resolve().parents[2] / "website"
_read = lambda p: (_W / p).read_text(encoding="utf-8")


def _all_source_text():
    out = []
    for pat in ("app/**/*.tsx", "app/**/*.ts", "components/*.tsx", "public/architecture/index.html"):
        for f in _W.glob(pat):
            out.append(_read(f.relative_to(_W)))
    return "\n".join(out)


def test_nav_has_exactly_the_four_surfaces():
    # REQ-593 as amended 2026-11-05: Home · Architecture · Contact · Log in; no Documentation page for now.
    nav = _read("components/SiteNav.tsx")
    for needle in ('href: "/"', '{ href: "/architecture/", label: "Architecture" }', '"/contact/"', 'https://app.testrobin.ai'):
        assert needle in nav, f"nav missing {needle}"
    assert "documentation" not in nav.lower()
    assert "register" not in nav.lower(), "no registration surface (REQ-593)"


def test_login_goes_to_the_app_subdomain():
    assert 'href="https://app.testrobin.ai"' in _read("components/SiteNav.tsx")


def test_no_email_address_anywhere():
    src = _all_source_text().lower()
    assert "mailto:" not in src
    assert not re.search(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", src), \
        "no email address may appear anywhere on the site (REQ-593)"


def test_contact_form_uses_the_shared_mail_function_source_tagged():
    form = _read("components/ContactForm.tsx")
    assert "sendcontactform" in form, "must post to the shared 9robots mail function"
    assert "source: testrobin.ai" in form, "messages must be source-tagged"
    assert "grecaptcha" in form and ".ready(" in form, "reCAPTCHA with ready() guard"
    assert "policies.google.com" in form, "ToS attribution required (badge is hidden by the family css)"


def test_indexable_metadata():
    layout = _read("app/layout.tsx")
    assert "noindex" not in layout.lower()
    assert "metadataBase" in layout and "openGraph" in layout
    assert (_W / "app/robots.ts").exists() and (_W / "app/sitemap.ts").exists()


_PUBLIC_PAGES = ("/", "/contact/", "/architecture/", "/privacy/")


def test_each_public_page_has_its_own_canonical_address_and_open_graph():
    seo = _read("app/seo.ts")
    assert "alternates: { canonical: path }" in seo and "url: path" in seo
    assert "siteName" in seo and "type:" in seo
    for page, path in (("app/contact/page.tsx", "/contact/"),):
        assert re.search(r'pageMetadata\(\s*"' + re.escape(path) + '"', _read(page)), page
    # The home page's title, description and Open Graph are the root layout's.
    assert 'alternates: { canonical: "/" }' in _read("app/page.tsx")
    assert "canonical" not in _read("app/layout.tsx"), "the not-found page must not get a canonical"
    arch = _read("public/architecture/index.html")
    assert '<link rel="canonical" href="https://testrobin.ai/architecture/">' in arch
    for prop in ("og:title", "og:description", "og:site_name", "og:type"):
        assert f'property="{prop}"' in arch, prop
    assert '<meta property="og:url" content="https://testrobin.ai/architecture/">' in arch


def test_every_public_page_is_in_the_sitemap_and_robots_names_it():
    sm = _read("app/sitemap.ts")
    for path in _PUBLIC_PAGES:
        assert f'"{path}"' in sm, path
    assert '"/documentation/"' not in sm, "no Documentation page for now (REQ-593, amended 2026-11-05)"
    assert 'sitemap: "https://testrobin.ai/sitemap.xml"' in _read("app/robots.ts")


def test_the_tab_shows_the_testrobin_icon():
    assert 'icons: { icon: "/assets/icon-32.png" }' in _read("app/layout.tsx")
    assert '<link rel="icon" href="/assets/icon-32.png">' in _read("public/architecture/index.html")
    assert (_W / "public/assets/icon-32.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_trailing_slash_policy_consistent():
    assert "trailingSlash: true" in _read("next.config.ts")
    sm = _read("app/sitemap.ts")
    assert '"/contact/"' in sm and '"/architecture/"' in sm


def test_architecture_copy_origin_fixes():
    arch = _read("public/architecture/index.html")
    assert 'href="https://testrobin.ai"' not in arch, \
        "copy CTAs must point at the app subdomain, not the website origin"
    assert 'href="https://app.testrobin.ai"' in arch
    assert "fonts.googleapis" not in arch and "fonts.gstatic" not in arch, \
        "the copy must not load remote fonts"
    assert "noindex" not in arch, "the website copy is indexable"
    assert (_W / "public/architecture/fonts/lato-400.woff2").exists()
    assert "@font-face{font-family:'Lato'" in _read("public/architecture/styles.css").replace(" ", "")


def test_cache_and_security_headers_config():
    y = _read("public/customHttp.yml")
    assert "/architecture/styles.css" in y and "no-cache, must-revalidate" in y
    assert "max-age=31536000, immutable" in y
    for h in ("X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options"):
        assert h in y, f"security header {h} missing"


def test_no_unhashed_architecture_url_is_cached_immutable():
    # REQ-592 criterion 8, amended by REQ-593 fonts: un-hashed URLs revalidate; only
    # Next's content-hashed bundles and the two architecture fonts may be immutable.
    rules = _read("public/customHttp.yml").split("- pattern:")[1:]
    for rule in rules:
        pattern = rule.splitlines()[0].strip().strip('"')
        if "immutable" in rule:
            assert pattern.startswith("/_next/static/") or pattern == "/architecture/fonts/**", f"{pattern} is cached immutable"


def test_architecture_lato_from_the_first_paint():
    # REQ-593 fonts (2026-11-09): both weights preloaded before the stylesheet, font-display block.
    arch = _read("public/architecture/index.html")
    for w in ("400", "700"):
        assert f'<link rel="preload" href="/architecture/fonts/lato-{w}.woff2" as="font" type="font/woff2" crossorigin>' in arch
    assert arch.index("lato-700.woff2") < arch.index('rel="stylesheet"') and 'href="/architecture/styles.css?v=9"' in arch
    css = _read("public/architecture/styles.css")
    assert css.count("font-display:block") == 2 and "font-display:swap" not in css


def test_every_architecture_file_has_one_cache_rule():
    # Rules that set Cache-Control must not overlap, and a new file must not lose revalidation unnoticed.
    y = _read("public/customHttp.yml")
    assert '"/architecture/**"' not in y
    for f in (_W / "public/architecture").iterdir():
        if f.is_file() and f.suffix != ".html":
            assert f'pattern: "/architecture/{f.name}"' in y, f.name


def test_static_export_configured():
    assert 'output: "export"' in _read("next.config.ts")


# --- no app state on the public pages (REQ-593, second amendment of 2026-11-05; REQ-594 clause 1) ---


def test_no_public_page_shows_the_app_state_or_contacts_the_app():
    # The public pages do not show the app's state, and loading them never contacts the app or its
    # wake controller (as on glasshood.ai).
    assert not (_W / "components/AppState.tsx").exists()
    served = [p for p in list((_W / "app").rglob("*")) + list((_W / "components").rglob("*")) + list((_W / "public").rglob("*"))
              if p.is_file() and p.suffix in {".tsx", ".ts", ".js", ".html", ".css"}]
    assert served
    for path in served:
        src = path.read_text(encoding="utf-8")
        assert "_wake/status" not in src and "app-state" not in src and "AppState" not in src, path
    arch = _read("public/architecture/index.html")
    assert '<div class="masthead-entry"><a href="https://app.testrobin.ai" class="login-button" target="_blank" rel="noopener noreferrer">Log in</a></div>' in arch


# --- the look (REQ-593 Look clause, 2026-10-20); computed styles and edges: TC-REQ-593-12 ---


def test_the_sites_own_styles_load_after_the_shared_design_system():
    layout = _read("app/layout.tsx")
    assert layout.index('import "./globals.css"') < layout.index('import "./site.css"')


def test_every_page_ends_with_the_footer_and_it_holds_no_company_or_legal_text():
    layout = _read("app/layout.tsx")
    assert layout.index("{children}") < layout.index("<SiteFooter />")
    footer = _read("components/SiteFooter.tsx")
    for href in ('"/"', '"/architecture/"', '"/contact/"', '"https://app.testrobin.ai"'):
        assert f"href: {href}" in footer, href
    assert "documentation" not in footer.lower()
    for legal in ("©", "&copy;", "copyright", "rights reserved", "gmbh"):
        assert legal not in footer.lower(), legal


def test_documentation_opens_the_architecture_reference():
    # REQ-593 as amended 2026-11-05: a link to /documentation/ opens the architecture reference; the page
    # is not indexed, its canonical address is the architecture page, and it is not in the sitemap.
    page = _read("app/documentation/page.tsx")
    assert '<meta httpEquiv="refresh" content="0; url=/architecture/" />' in page
    assert "robots: { index: false, follow: true }" in page
    assert 'alternates: { canonical: "https://testrobin.ai/architecture/" }' in page
    assert '<a href="/architecture/">' in page and "pageMetadata" not in page


def test_the_masthead_marks_the_current_page():
    assert "aria-current" in _read("components/SiteNav.tsx")


def test_see_the_architecture_opens_the_reference_itself():
    assert re.search(r'<a href="/architecture/" className="button">\s*See the architecture',
                     _read("app/page.tsx"))


def test_the_architecture_page_carries_the_sites_masthead_and_footer():
    arch = _read("public/architecture/index.html")
    masthead = arch.split('<header class="masthead">', 1)[1].split("</header>", 1)[0]
    assert '<a href="/" aria-label="TestRobin — home" class="masthead-logo">' in masthead
    for href, label in (("/", "Home"), ("/contact/", "Contact")):
        assert f'<a href="{href}" class="masthead-link">{label}</a>' in masthead
    assert '<a href="/architecture/" class="masthead-link" aria-current="page">Architecture</a>' in masthead
    footer = arch.split('<footer class="footer">', 1)[1].split("</footer>", 1)[0]
    assert "documentation" not in (masthead + footer).lower()
    for href in ("/", "/architecture/", "/contact/", "https://app.testrobin.ai"):
        new_tab = ' target="_blank" rel="noopener noreferrer"' if href.startswith("https://") else ""
        assert f'<a href="{href}" class="site-footer-link"{new_tab}>' in footer, href
    assert '<h1 class="page-title">Architecture reference</h1>' in arch
    # No logo opens the app: the only TestRobin logos are the masthead's (Home) and the footer's.
    assert "pd-logo" not in arch and arch.count('alt="TestRobin"') == 2


def _shared_block(css):
    start = css.index("==== masthead and footer: start ====")
    body = css[css.index("*/", start) + 2:css.index("/* ==== masthead and footer: end ====")]
    return " ".join(re.sub(r"/\*.*?\*/", "", body, flags=re.S).split())


def test_the_architecture_page_has_the_same_masthead_and_footer_styles():
    site = _shared_block(_read("app/site.css"))
    assert ".masthead-link" in site and ".site-footer-row" in site and ".page-title" in site
    assert _shared_block(_read("public/architecture/styles.css")) == site


# --- standalone service (REQ-593, amended 2026-10-17): no served file names 9robots ---


# Every spelling the deploy check refuses: "9robots", "9Robots", "9 Robots", "9-robots",
# "Nine Robots". grep matches line by line, so its [[:space:]] is space, tab, CR, FF or VT.
_NAMES_9ROBOTS = re.compile(rb"(?:9|nine)[ \t\r\f\v_-]*robots", re.IGNORECASE)


def test_files_served_verbatim_do_not_name_9robots():
    # public/ is copied into the build unchanged, comments included.
    named = [str(f.relative_to(_W)) for f in (_W / "public").rglob("*")
             if f.is_file() and _NAMES_9ROBOTS.search(f.read_bytes())]
    assert not named, f"served files name 9robots: {named}"


_DEPLOY = _W.parent / "deploy/aws/deploy-website.sh"


def _run_deploy(tmp_path, out_files):
    """Run deploy-website.sh on a fake build, with a stub `aws` that reports being reached."""
    script = tmp_path / "repo/deploy/aws/deploy-website.sh"
    script.parent.mkdir(parents=True)
    script.write_text(_DEPLOY.read_text(encoding="utf-8"), encoding="utf-8")
    for rel, text in out_files.items():
        f = tmp_path / "repo/website/out" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    stub = tmp_path / "bin/aws"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\necho REACHED-AWS >&2\nexit 97\n")
    stub.chmod(0o755)
    env = dict(os.environ, PATH=f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env)


@pytest.mark.parametrize("spelling", ["9robots", "9Robots", "9 Robots", "9-robots", "9_ROBOTS",
                                      "9\tRobots", "Nine Robots", "nine-robots", "NINEROBOTS"])
def test_deploy_refuses_a_build_that_names_9robots(tmp_path, spelling):
    r = _run_deploy(tmp_path, {"index.html": "<p>TestRobin</p>",
                               "architecture/styles.css": f"/* from {spelling} */"})
    assert r.returncode == 1, r.stderr
    assert "name 9robots" in r.stderr and "architecture/styles.css" in r.stderr
    assert "REACHED-AWS" not in r.stderr, "the check must run before anything touches AWS"


def test_deploy_passes_a_clean_build_on_to_aws(tmp_path):
    r = _run_deploy(tmp_path, {"index.html": "<p>TestRobin</p>"})
    assert "REACHED-AWS" in r.stderr and r.returncode == 97, r.stderr


# --- the build manifest (REQ-592): the site must be buildable from the repository ---


def _tracked(path):
    """True or False from git; None when git cannot say (no checkout, or git itself fails)."""
    try:
        r = subprocess.run(
            ["git", "-C", str(_W.parent), "ls-files", "--error-unmatch", path],
            capture_output=True, text=True, check=False,
        )
    except OSError:
        return None
    if r.returncode == 0:
        return True
    return False if "did not match" in r.stderr else None


def test_build_manifest_is_in_the_repository():
    # Found 2026-10-13: both files were gitignored and existed only in one
    # clone, so `make deploy-website` could not build from main.
    for name in ("website/package.json", "website/package-lock.json"):
        assert (_W.parent / name).is_file(), f"{name} is missing"
        state = _tracked(name)
        if state is None:
            pytest.skip("git cannot answer here, so tracking is not checked")
        assert state, f"{name} exists but git does not track it (see .gitignore)"


def test_gitignore_un_ignores_the_website_manifest():
    lines = (_W.parent / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "!website/package.json" in lines
    assert "!website/package-lock.json" in lines


def test_manifest_has_the_build_script_the_makefile_runs():
    assert json.loads(_read("package.json"))["scripts"]["build"] == "next build"
    makefile = (_W.parent / "Makefile").read_text(encoding="utf-8")
    # npm ci first: a clean checkout has no node_modules, and the lockfile decides the versions
    assert "cd website && npm ci && npm run build" in makefile


def test_lockfile_matches_the_manifest():
    pkg = json.loads(_read("package.json"))
    root = json.loads(_read("package-lock.json"))["packages"][""]
    assert root.get("dependencies") == pkg.get("dependencies")
    assert root.get("devDependencies") == pkg.get("devDependencies")


# --- the masthead logo (REQ-593, amended 2026-11-07) ---
# The masthead shows the designer's TestRobin logo (public/img/logo.png) unchanged, sized by its word: "TestRobin" is
# as tall as "GlassHood" in glasshood.ai's masthead. GlassHood's masthead image (glasshood-logo-nav.png, 581 x 132)
# has its word on rows 35 to 95 at half coverage, 61/132 of its height, in a 43 px box (39 px below 768 px): the
# word is 19.87 px tall (18.02 px). The cube keeps the designer's proportions, so it is taller than GlassHood's icon.

_DESIGNER_LOGO = _W / "public/img/logo.png"
_GLASSHOOD_WORD_PX = {"desktop": 61 / 132 * 43, "phone": 61 / 132 * 39}


def _png_rgba_rows(path):
    """Width, height, bytes per pixel and decoded rows of an 8-bit, non-interlaced RGB(A) PNG."""
    import struct
    import zlib
    data, pos, idat = path.read_bytes(), 8, b""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    while pos < len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + length]
        if kind == b"IHDR":
            width, height, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
            assert depth == 8 and ctype in (2, 6) and interlace == 0
            bpp = 4 if ctype == 6 else 3
        elif kind == b"IDAT":
            idat += chunk
        pos += 12 + length
    raw, stride, prev, rows = zlib.decompress(idat), width * bpp, bytearray(width * bpp), []
    for y in range(height):
        kind, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a, b = (line[i - bpp] if i >= bpp else 0), prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if kind == 1: line[i] = (line[i] + a) & 255
            elif kind == 2: line[i] = (line[i] + b) & 255
            elif kind == 3: line[i] = (line[i] + (a + b) // 2) & 255
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(bytes(line))
        prev = line
    return width, height, bpp, rows


def _logo_rows(path):
    """Width, height, and the first and last rows of the icon and of the word at half coverage (alpha at least
    128 and not near-white, the usual edge of a smoothed shape), the word being everything right of the widest
    empty column gap, which separates it from the icon."""
    width, height, bpp, rows = _png_rgba_rows(path)
    seen = lambda row, x: ((row[x * bpp + 3] if bpp == 4 else 255) >= 128 and sum(row[x * bpp:x * bpp + 3]) < 3 * 245)
    cols = [any(seen(row, x) for row in rows) for x in range(width)]
    gaps, start = [], None
    for x, c in enumerate(cols + [True]):
        if not c and start is None:
            start = x
        elif c and start is not None:
            gaps.append((x - start, x)); start = None
    word_from = max(g for g in gaps if g[1] < width)[1]
    icon = [y for y, row in enumerate(rows) if any(seen(row, x) for x in range(word_from))]
    word = [y for y, row in enumerate(rows) if any(seen(row, x) for x in range(word_from, width))]
    return width, height, (icon[0], icon[-1]), (word[0], word[-1])


def test_the_masthead_shows_the_designers_logo_sized_by_its_word_and_never_faded():
    # The box is 65 px (59 px below 768 px), so that the word is as tall as GlassHood's on glasshood.ai; the image is
    # the designer's logo itself; neither the masthead nor the footer logo is faded or changes when pointed at. Home,
    # Contact and the architecture page use the same image, and the old cut (logo-nav.png) is gone.
    css = " ".join(re.sub(r"/\*.*?\*/", "", _read("app/site.css"), flags=re.S).split())
    assert ".masthead-logo img { display: block; height: 65px; width: auto; }" in css
    assert ".masthead-logo { margin-right: 24px; } .masthead-logo img { height: 59px; }" in css
    rules = re.findall(r"([^{}]+)\{([^{}]*)\}", css)
    logo_rules = [(sel.strip(), body) for sel, body in rules if "masthead-logo" in sel or "site-footer-brand" in sel]
    assert logo_rules and all("opacity" not in body for _, body in logo_rules)
    assert not any(":hover" in sel for sel, _ in logo_rules)
    assert '<img src="/img/logo.png" alt="TestRobin" width={1146} height={416} />' in _read("components/SiteNav.tsx")
    assert 'class="masthead-logo"><img src="/img/logo.png" alt="TestRobin" width="1146" height="416"></a>' in _read("public/architecture/index.html")
    assert not (_W / "public/img/logo-nav.png").exists()
    width, height, icon, word = _logo_rows(_DESIGNER_LOGO)
    assert (width, height) == (1146, 416)
    share = (word[1] - word[0] + 1) / height
    for box, key in ((65, "desktop"), (59, "phone")):
        assert abs(share * box - _GLASSHOOD_WORD_PX[key]) < 0.3, f"{key}: TestRobin's word {share * box:.2f} px, GlassHood's {_GLASSHOOD_WORD_PX[key]:.2f} px"
    # The cube is the taller part, as in the designer's logo: it runs almost the full height of the image.
    assert (icon[1] - icon[0] + 1) / height > 0.97

def test_no_wash_and_blue_when_pointed_at():
    # REQ-593, second amendment of 2026-11-05, points 3 and 5 (as on glasshood.ai): no colour wash behind
    # the hero; buttons, Log in included, and the architecture page's top cards use the blue when pointed at.
    assert "hero-wash" not in _read("app/page.tsx") and "hero-wash" not in _read("app/site.css")
    site = " ".join(re.sub(r"/\*.*?\*/", "", _read("app/site.css"), flags=re.S).split())
    assert "a.button:hover, button.button:hover, .cta a.button:hover { background: var(--blue); border-color: var(--blue); }" in site
    for css in (site, " ".join(re.sub(r"/\*.*?\*/", "", _read("public/architecture/styles.css"), flags=re.S).split())):
        assert ".login-button:hover { background: var(--blue); border-color: var(--blue);" in css
    arch = _read("public/architecture/styles.css")
    assert "a.button:hover{background:var(--blue);border-color:var(--blue);color:#fff;" in arch
    assert ".pd-card:hover{transform:translateY(-2px);box-shadow:0 6px 20px rgba(0,0,0,.06);border-color:var(--blue)}" in arch
    assert re.search(r"\.pd-card-overlay-text\{[^}]*background:var\(--blue\)", arch)


# REQ-593, third amendment of 2026-11-07: Home is the short version, in the words of the product deck "9robots Overview and
# Products" of 2026-11-07; the longer texts are on 9robots.ai's TestRobin page.
_PAIN_POINTS = [
    "Testers and Quality are overloaded when AI can do 50–90% of manual testing and evidence collection currently done by human testers.",
    "Regression testing needs to be executed in hours after an outage while human testing takes days to weeks.",
    "Minor UI changes and internal UI ID changes (for example, generated identifiers in Angular applications that can change between builds) create script maintenance effort for non-AI-based test automation.",
]
_HOW_IT_WORKS_POINTS = [
    "Test cases are written in plain language, with no scripts or selectors to maintain.",
    "An AI agent runs them in a real browser, reading the screen like a person and choosing each next step.",
    "It also flags what a script would miss: unexpected popups, error banners, layout problems.",
    "Every action is recorded as it runs: screenshot, timestamp and cryptographic hash.",
    "Each run produces a step-by-step evidence report.",
]

# REQ-593, fourth amendment of 2026-11-06, and third amendment of 2026-11-07: Home answers what TestRobin is, the pain
# it solves and how it works; the cards' texts are the deck's (How it works keeps its card text, What it is its section).
_HOME_CARDS = {
    "what-it-is": ("What it is",
                   "AI UI vision-only and AI API test execution from test cases written in plain language.",
                   "TestRobin reads your test case, written in plain language. An AI agent then works through your application the way a "
                   "person would: no selectors, no modelling project, no code. It finds each control by what it is, not by where it sits in "
                   "the page's code, so a test keeps working when the interface changes. Every step becomes evidence as it happens — the "
                   "screenshot, the timestamp and a cryptographic seal — not a recording made afterwards."),
    "the-problem": ("The pain it solves", _PAIN_POINTS[0], None),
    "how-it-works": ("How it works",
                     "A vision-only agent runs plain-English steps in a real browser, verifies each step before moving on, and seals every run as an evidence report.",
                     None),
}



def test_the_hero_shows_live_demo_and_see_the_architecture_as_on_glasshood_ai():
    # REQ-593, second amendment of 2026-11-07 (and REQ-598 clause 1): glasshood.ai's two hero buttons, in its order;
    # Log in stays in the masthead alone.
    page = _read("app/page.tsx")
    start = page.index('<section className="hero">')
    hero = page[start:page.index("</section>", start)]
    buttons = re.findall(r'<a href="([^"]+)" className="button"(?: target="_blank" rel="noopener noreferrer")?>\s*([^<]+?)\s*</a>', hero)
    assert buttons == [("https://app.testrobin.ai/demo", "Live demo &rarr;"), ("/architecture/", "See the architecture &rarr;")]
    assert "Log in" not in hero
    nav = _read("components/SiteNav.tsx")
    assert "Log in" in nav and "Live demo" not in nav and "app.testrobin.ai/demo" not in nav

def test_home_answers_what_it_is_the_problem_it_solves_and_how_it_works():
    # Each card can be clicked as a whole; it scrolls to its section further down on Home (the sections are visible
    # from the start since 2026-11-08). How it works restates the architecture page and leads on to it.
    page = _read("app/page.tsx")
    assert "<HomeCards cards={features} />" in page
    order = [page.index(f'id: "{cid}"') for cid in _HOME_CARDS]
    assert order == sorted(order), "What it is, then The problem it solves, then How it works"
    for cid, (title, text, detail) in _HOME_CARDS.items():
        assert f'title: "{title}",' in page and f"text: {json.dumps(text, ensure_ascii=False)}," in page, cid
        if detail:
            assert f"detail: {json.dumps(detail, ensure_ascii=False)}," in page, cid
    pain = page[page.index('id: "the-problem"'):page.index('id: "how-it-works"')]
    assert re.findall(r'<li>\{(".*?")\}</li>', pain) == [json.dumps(x, ensure_ascii=False) for x in _PAIN_POINTS]
    how = page[page.index('id: "how-it-works"'):]
    assert re.findall(r'<li>\{(".*?")\}</li>', how) == [json.dumps(x, ensure_ascii=False) for x in _HOW_IT_WORKS_POINTS]
    assert "<h3>" not in how
    # The hero is the deck's title; the cards carry no icon.
    assert '<span className="hero-title-first">AI test execution</span>{" "}' in page
    assert '<span className="hero-title-rest">with evidence captured as it runs</span>' in page
    assert "icon(" not in page and "pd-card-icon" not in page
    assert '<a href="/architecture/" className="button">' in how and "See the architecture &rarr;" in how
    assert "Where we are today" not in page
    cards = _read("components/HomeCards.tsx")
    assert cards.startswith('"use client";') and "icon" not in cards
    assert 'href={`#${c.id}`}' in cards and "e.preventDefault();" in cards and "setOpen" not in cards
    assert 'scrollIntoView({ behavior: "smooth", block: "start" })' in cards
    assert '<div className="home-details">' in cards and "hidden={" not in cards and "Click to read the section &rarr;" in cards
    assert '{typeof c.detail === "string" ? <p>{c.detail}</p> : c.detail}' in cards
    css = " ".join(re.sub(r"/\*.*?\*/", "", _read("app/site.css"), flags=re.S).split())
    assert ".feature-link:hover { transform: translateY(-2px); box-shadow: 0 6px 20px rgba(0, 0, 0, 0.06); border-color: var(--blue); }" in css
    assert re.search(r"\.feature-overlay-text \{[^}]*background: var\(--blue\);", css)
    assert '.feature-link .feature-text::after { content: "Click to read the section →";' in css
    # glasshood.ai's text smoothing and its rules for the sections' lists (REQ-593, third amendment of 2026-11-07).
    assert "body { -webkit-font-smoothing: antialiased; }" in css
    assert ".home-detail ul { margin: 0; padding-left: 24px; max-width: 760px; list-style: disc; }" in css
    assert ".home-detail li { font-size: 19px; line-height: 1.55; color: var(--sub); } .home-detail li + li { margin-top: 8px; }" in css


def test_the_architecture_pages_implementation_rows_fit_a_phone():
    # REQ-593 phone rule: nothing overflows at 320 px, with every section open. The rows in Implementation
    # details had a fixed 130 px label column, so a long word pushed them 14 px past a 320 px screen once the
    # section was open; up to 480 px the label now sits above its text.
    arch = _read("public/architecture/styles.css")
    assert ".impl-item>strong{flex:0 0 130px;color:var(--navy)}" in arch
    assert "@media(max-width:480px){.impl-item{flex-direction:column;gap:2px}.impl-item>strong{flex:none}}" in arch


def test_a_mistyped_address_shows_the_sites_own_not_found_page():
    # REQ-593, third amendment of 2026-11-06: the site's own not-found page, like glasshood.ai's (the masthead and
    # the footer come from the layout), instead of Next's default page, whose own styles turn the page black when
    # the visitor's system is in dark mode. Not indexed (Next marks not-found pages noindex) and no canonical.
    page = _read("app/not-found.tsx")
    assert '<h1 className="page-title">Page not found</h1>' in page
    assert 'There is no page at this address. <a href="/">Go to the home page</a>.' in page
    assert 'title: "Page not found — TestRobin"' in page
    assert "canonical" not in page and "canonical" not in _read("app/layout.tsx")
    css = " ".join(re.sub(r"/\*.*?\*/", "", _read("app/site.css") + _read("app/globals.css"), flags=re.S).split())
    assert "prefers-color-scheme" not in css, "the site has one white look, whatever the visitor's system setting"


# REQ-593, amendment of 2026-11-08 (clause 6): the site follows the deck of 8 November 2026.
_STATUS = "Live and operational: try it at testrobin.ai/demo"


def _plain(markup):
    return " ".join(re.sub(r"<[^>]+>", "", markup).split())


def test_home_shows_the_decks_status_heading_and_pain():
    page = _read("app/page.tsx")
    section = re.search(r'<section id="where-we-are" className="site-wrap home-detail">(.*?)</section>', page, re.S).group(1)
    assert "<h2>Where we are</h2>" in section and _STATUS in _plain(section)
    assert '<a href="https://testrobin.ai/demo" target="_blank" rel="noopener noreferrer">testrobin.ai/demo</a>' in section
    assert page.index('id="where-we-are"') < page.index("<HomeCards cards={features} />")
    assert "AI test execution with evidence captured as it runs" in _plain(
        page[page.index("<h1"):page.index("</h1>")].replace('{" "}', " "))
    assert 'text: "AI UI vision-only and AI API test execution from test cases written in plain language.",' in page
    assert "50–90% of manual testing" in page and "in hours after an outage" in page
    assert "generated identifiers in Angular applications that can change between builds" in page


def test_the_architecture_page_shows_status_evidence_report_and_api_testing():
    arch = _read("public/architecture/index.html")
    status = arch.split('<p class="pd-hero"><strong>Where we are.</strong>', 1)[1].split("</p>", 1)[0]
    assert _STATUS in _plain(status)
    assert "step-by-step evidence report" in arch and "step-by-step evidence record" not in arch
    section = re.search(r'<section class="pd-section" id="api-testing">(.*?)</section>', arch, re.S).group(1)
    assert "<h2>API testing</h2>" in section and "step-by-step evidence report" in section


def test_sections_are_visible_on_load():
    # REQ-593 amended 2026-11-08: hero cards stay as navigation; nothing is hidden until a click.
    root = Path(__file__).resolve().parents[2] / "website"
    site_css = (root / "app" / "globals.css").read_text(encoding="utf-8")
    arch_css = (root / "public" / "architecture" / "styles.css").read_text(encoding="utf-8")
    block = site_css.split(".pd-hidden-until-reveal {", 1)[1].split("}", 1)[0]
    assert "display: block" in block and "display: none" not in block
    assert ".pd-hidden-until-reveal{display:block}" in arch_css and ".pd-hidden-until-reveal{display:none}" not in arch_css


def test_app_links_open_a_new_tab_and_site_links_do_not():
    """REQ-593, amended 2026-11-10: links into the app open a new tab with no opener; site links do not."""
    app = re.compile(r'^https://(app\.testrobin\.ai|testrobin\.ai/demo)')
    sources = {
        "SiteNav.tsx": _read("components/SiteNav.tsx"),
        "page.tsx": _read("app/page.tsx"),
        "architecture": _read("public/architecture/index.html"),
    }
    seen = 0
    for name, text in sources.items():
        for tag in re.findall(r"<a\s[^>]*>", text):
            m = re.search(r'href="([^"]*)"', tag)
            if not m:
                continue
            if app.match(m.group(1)):
                seen += 1
                assert 'target="_blank"' in tag and 'rel="noopener noreferrer"' in tag, (name, tag)
            elif m.group(1).startswith(("/", "#")):
                assert " target=" not in tag, (name, tag)
    assert seen >= 6
    footer = _read("components/SiteFooter.tsx")
    assert '{...(l.href.startsWith("https://app.") ? { target: "_blank", rel: "noopener noreferrer" } : {})}' in footer


def test_search_findability():
    """REQ-593, second amendment of 2026-11-10: TestRobin stays standalone."""
    footer = _read("components/SiteFooter.tsx")
    links = footer.split("const links", 1)[1].split("];", 1)[0]
    assert "9robots" not in links
    page = _read("app/page.tsx")
    assert '<script type="application/ld+json" dangerouslySetInnerHTML={{ __html: JSON.stringify(STRUCTURED_DATA) }} />' in page
    assert 'description: "AI test execution with evidence captured as it runs"' in page
    assert '<span className="hero-title-first">AI test execution</span>{" "}' in page
    assert '<span className="hero-title-rest">with evidence captured as it runs</span>' in page
    data = page.split("const STRUCTURED_DATA = {", 1)[1].split("};", 1)[0]
    assert "creator" not in data and "publisher" not in data and "9robots" not in data
    bad = re.compile(r"\bvalidated\b|\bcompliant\b|FDA[- ]approved", re.I)
    for rel in ("app/page.tsx", "app/layout.tsx", "components/SiteFooter.tsx", "public/architecture/index.html"):
        assert not bad.search(_read(rel)), rel
