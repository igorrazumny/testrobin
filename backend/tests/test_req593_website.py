"""REQ-593: structural guards for the TestRobin product website (website/).

Source-level, dependency-free assertions (no npm build needed) locking the
requirement's testable criteria: four surfaces, login to the app subdomain,
form-only contact on the shared mail function with no email address anywhere,
indexable metadata, and the architecture copy's origin-shift + self-hosted-font
fixes. The deploy script's live verification covers the served behavior.
"""
import json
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
    nav = _read("components/SiteNav.tsx")
    for needle in ('href: "/"', '"/documentation/"', '"/contact/"', 'https://app.testrobin.ai'):
        assert needle in nav, f"nav missing {needle}"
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


def test_trailing_slash_policy_consistent():
    assert "trailingSlash: true" in _read("next.config.ts")
    sm = _read("app/sitemap.ts")
    assert '"/documentation/"' in sm and '"/contact/"' in sm and '"/architecture/"' in sm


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
    assert "/architecture/*" in y and "no-cache, must-revalidate" in y
    assert "max-age=31536000, immutable" in y
    for h in ("X-Content-Type-Options", "Referrer-Policy", "X-Frame-Options"):
        assert h in y, f"security header {h} missing"


def test_no_unhashed_architecture_url_is_cached_immutable():
    # REQ-592 criterion 8: un-hashed URLs, the architecture fonts included,
    # revalidate; only Next's content-hashed bundles may be immutable.
    rules = _read("public/customHttp.yml").split("- pattern:")[1:]
    for rule in rules:
        pattern = rule.splitlines()[0].strip().strip('"')
        if "immutable" in rule:
            assert pattern.startswith("/_next/static/"), f"{pattern} is cached immutable"


def test_static_export_configured():
    assert 'output: "export"' in _read("next.config.ts")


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
