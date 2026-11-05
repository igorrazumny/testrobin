"""REQ-593, Privacy page clause (2026-11-04): testrobin.ai/privacy/.

Source-level checks of the page's words and links, like test_req593_website.py. Comments
in the sources may mention 9robots; the build drops them, so "only the Privacy page names
the company" is checked where it matters: by the deploy script on the files about to be
served, run here on fake builds with a stub in place of the aws CLI.
"""
import re

import pytest

from backend.tests.test_req593_website import _read, _run_deploy

PAGE = "app/privacy/page.tsx"


def _words(src):
    """The page's text as a reader sees it: JSX spacing and apostrophes resolved, one space."""
    src = src.replace('{" "}', " ").replace("&rsquo;", "'")
    return " ".join(re.sub(r"<[^>]+>", " ", src).split())


def test_the_page_has_its_own_metadata_and_is_in_the_sitemap():
    assert re.search(r'pageMetadata\(\s*"/privacy/"', _read(PAGE))
    assert '"/privacy/"' in _read("app/sitemap.ts")


@pytest.mark.parametrize("point,phrases", [
    ("1 who is responsible", ["9RobotsAI GmbH, Switzerland, is responsible for the personal data"]),
    ("2 what the form collects and why", ["your name, your email address and your message",
                                          "We use them only to answer you"]),
    ("3 reCAPTCHA", ["the contact page uses Google reCAPTCHA", "may set its own cookies",
                     'href="https://policies.google.com/privacy"']),
    ("4 where a message goes", ["a mail service on Google Cloud in Zurich", "our team's inbox at Google",
                                "until it is no longer needed, or deleted sooner if you ask",
                                "The website itself stores nothing"]),
    ("5 hosting", ["Amazon Web Services hosts this website", "IP addresses",
                   "no cookies of its own and uses no analytics"]),
    ("6 outside Switzerland", ["outside Switzerland, including in the USA"]),
    ("7 requests", ["what we keep about you", "have your message deleted", 'href="/contact/"']),
])
def test_the_page_says_each_point_of_the_clause(point, phrases):
    raw, words = _read(PAGE), _words(_read(PAGE))
    for phrase in phrases:
        assert phrase in (raw if phrase.startswith("href=") else words), f"{point}: {phrase}"


def test_the_footer_and_the_contact_form_link_to_it():
    footer = _read("components/SiteFooter.tsx")
    assert '{ href: "/privacy/", label: "Privacy" }' in footer
    form = _words(_read("components/ContactForm.tsx"))
    assert "We use your name, email address and message only to answer you." in form
    assert 'href="/privacy/"' in _read("components/ContactForm.tsx")


def test_the_architecture_pages_footer_links_to_it_too():
    # "Every footer": the architecture page is a static file with its own copy of the footer
    # (public/architecture/index.html), so it must list the same links as SiteFooter.
    react = re.findall(r'\{ href: "([^"]+)", label: "([^"]+)" \}', _read("components/SiteFooter.tsx"))
    page = _read("public/architecture/index.html")
    nav = page[page.index('<nav class="site-footer-links"'):]
    static = re.findall(r'<a href="([^"]+)" class="site-footer-link">([^<]+)</a>', nav[:nav.index("</nav>")])
    assert ("/privacy/", "Privacy") in react
    assert static == react


def test_deploy_passes_a_build_whose_privacy_page_names_the_company(tmp_path):
    r = _run_deploy(tmp_path, {"index.html": "<p>TestRobin</p>",
                               "privacy/index.html": "<p>9RobotsAI GmbH, Switzerland</p>",
                               "privacy/__next.privacy.__PAGE__.txt": "9RobotsAI GmbH, Switzerland"})
    assert "REACHED-AWS" in r.stderr and r.returncode == 97, r.stderr


@pytest.mark.parametrize("other", ["contact/index.html", "index.html", "privacy.html", "privacyx/index.html",
                                   "privacy-notes/index.html", "x/privacy/index.html",
                                   "_next/static/chunks/app/privacy/page.js"])
def test_deploy_refuses_a_build_in_which_another_file_names_it(tmp_path, other):
    files = {"index.html": "<p>TestRobin</p>", "privacy/index.html": "<p>9RobotsAI GmbH</p>"}
    files[other] = "<p>by 9RobotsAI</p>"
    r = _run_deploy(tmp_path, files)
    assert r.returncode == 1, r.stderr
    listed = [line.split("/website/out/", 1)[1] for line in r.stderr.splitlines() if "/website/out/" in line]
    assert "name 9robots" in r.stderr and listed == [other], r.stderr
    assert "REACHED-AWS" not in r.stderr, "the check must run before anything touches AWS"
