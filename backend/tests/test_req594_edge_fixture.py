"""REQ-594 clause 6, step 6 part 3, the disposable half: the inert fixture function (deploy/aws/edge_fixture/fixture.py),
TC-REQ-594-75. The handler is loaded as it is and given function-URL events."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "deploy" / "aws" / "waking-page" / "index.html"


def load():
    spec = importlib.util.spec_from_file_location("edge_fixture", ROOT / "deploy" / "aws" / "edge_fixture" / "fixture.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fixture = load()
NOW = 1796166000.0


def ask(path, method="GET", now=NOW):
    return fixture.handle({"rawPath": path, "requestContext": {"http": {"method": method}}}, lambda: "<html>the page</html>", now)


@pytest.mark.parametrize("path, status, answer, body", [
    ("/_wake/page", 200, "page", "<html>the page</html>"),
    ("/e/502", 502, "502", "fixture 502\n"), ("/e/503", 503, "503", "fixture 503\n"), ("/e/504", 504, "504", "fixture 504\n"),
    ("/e/503/unmapped-a1", 503, "503", "fixture 503\n"), ("/ok", 200, "ok", "fixture ok\n"), ("/ok/t-2", 200, "ok", "fixture ok\n"),
    (f"/flip/{int(NOW) + 5}/fixed", 503, "flip-before", "fixture flip before\n"),
    (f"/flip/{int(NOW)}/fixed", 200, "flip-after", "fixture flip after\n"),
    (f"/flip/{int(NOW) - 5}/new-token-7", 200, "flip-after", "fixture flip after\n"),
    ("/", 404, "404", "fixture nothing here\n"), ("/e/500", 404, "404", "fixture nothing here\n"), ("/e/503/", 404, "404", "fixture nothing here\n"),
    ("/_wake", 404, "404", "fixture nothing here\n"), ("/_wake/status", 404, "404", "fixture nothing here\n"), ("/_wake/page/x", 404, "404", "fixture nothing here\n"),
    ("/flip/12/x", 404, "404", "fixture nothing here\n"), ("/flip/1796166000", 404, "404", "fixture nothing here\n"),
    ("/fixture-no-wake", 404, "404", "fixture nothing here\n"), ("/fixture-no-status", 404, "404", "fixture nothing here\n"),
    ("/e/503/has a space", 404, "404", "fixture nothing here\n"), ("/e/503/" + "a" * 65, 404, "404", "fixture nothing here\n"),
])
def test_it_answers_by_the_path_alone(path, status, answer, body):
    got = ask(path)
    assert (got["statusCode"], got["headers"]["X-Fixture-Answer"], got["body"]) == (status, answer, body)
    assert got["headers"]["Cache-Control"] == "no-store" and got["headers"]["X-Fixture-Clock"] == f"{NOW:.3f}" and got["isBase64Encoded"] is False
    assert got["headers"]["Content-Type"].startswith("text/html" if answer == "page" else "text/plain")


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "OPTIONS", "", "get "])
@pytest.mark.parametrize("path", ["/_wake/page", "/_wake", "/e/503", "/ok", "/"])
def test_only_get_and_head_are_answered(method, path):
    got = ask(path, method)
    assert got["statusCode"] == 405 and got["headers"]["X-Fixture-Answer"] == "405"
    assert ask(path, "HEAD")["statusCode"] == ask(path)["statusCode"] and ask(path, "head")["statusCode"] == ask(path)["statusCode"]


@pytest.mark.parametrize("path", ["/_wake/page", "/e/502", "/e/503/t", "/e/504", "/ok", "/flip/1796166005/k", "/flip/1796165990/k", "/nothing"])
def test_head_is_the_same_answer_without_a_body(path):
    get, head = ask(path), ask(path, "HEAD")
    assert head["body"] == "" and get["body"] != "" and head["statusCode"] == get["statusCode"] and head["headers"] == get["headers"]
    assert "Content-Length" not in head["headers"]


def test_head_of_the_page_does_not_even_read_it():
    def page():
        raise AssertionError("the page was read for a HEAD")
    got = fixture.handle({"rawPath": "/_wake/page", "requestContext": {"http": {"method": "HEAD"}}}, page, NOW)
    assert got["statusCode"] == 200 and got["body"] == ""


@pytest.mark.parametrize("event", [None, [], "x", {}, {"rawPath": None}, {"requestContext": None, "rawPath": "/ok"}])
def test_an_event_that_is_no_request_is_refused_and_never_raises(event):
    assert fixture.handle(event, lambda: "p", NOW)["statusCode"] == 405


def test_the_flip_switches_exactly_at_its_threshold_by_this_functions_clock():
    path = "/flip/1796166000/k"
    assert [ask(path, now=t)["statusCode"] for t in (1796165999.999, 1796166000.0, 1796166000.001)] == [503, 200, 200]


def test_the_real_page_is_neutered_in_exactly_its_two_urls_and_can_reach_nothing_of_the_wake():
    page = PAGE.read_text(encoding="utf-8")
    made = fixture.neuter(page)
    changed = [(a, b) for a, b in zip(page.splitlines(), made.splitlines()) if a != b]
    assert changed == [('  var STATUS_URL = "/_wake/status";', '  var STATUS_URL = "/fixture-no-status";'),
                       ('  var WAKE_URL = "/_wake";', '  var WAKE_URL = "/fixture-no-wake";')]
    assert len(made.splitlines()) == len(page.splitlines()) and '"/_wake' not in made
    for path in ("/fixture-no-status", "/fixture-no-wake"):                 # where the copy's script would go: nothing is there
        assert ask(path)["statusCode"] == 404 and ask(path, "POST")["statusCode"] == 405


@pytest.mark.parametrize("bend", [
    lambda p: p.replace('  var WAKE_URL = "/_wake";\n', ""),
    lambda p: p + '  var WAKE_URL = "/_wake";\n',
    lambda p: p.replace('  var STATUS_URL = "/_wake/status";\n', '  var STATUS_URL = "/_wake/status2";\n'),
    lambda p: p + '<script>fetch("/_wake", {method: "POST"})</script>',
])
def test_a_page_whose_urls_are_not_where_they_were_is_not_neutered_silently(bend):
    with pytest.raises(ValueError):
        fixture.neuter(bend(PAGE.read_text(encoding="utf-8")))


def test_it_imports_nothing_that_could_reach_another_service():
    text = (ROOT / "deploy" / "aws" / "edge_fixture" / "fixture.py").read_text()
    imports = sorted(line.split()[1] for line in text.splitlines() if line.startswith("import ") or line.startswith("from "))
    assert imports == ["hashlib", "io", "os", "pathlib", "re", "time", "zipfile"] and "boto" not in text and "urllib" not in text and "socket" not in text


def test_the_package_is_the_reviewed_page_neutered_and_this_file_as_the_same_bytes_every_time(tmp_path):
    import hashlib
    import io
    import zipfile
    page, code = PAGE.read_bytes(), (ROOT / "deploy" / "aws" / "edge_fixture" / "fixture.py").read_bytes()
    assert hashlib.sha256(page).hexdigest() == fixture.REVIEWED_PAGE      # the page on main is the one pinned; a changed page fails here first
    made, facts = fixture.package(page, code)
    again, _ = fixture.package(page, code)
    assert made == again and facts["zip_sha256"] == hashlib.sha256(made).hexdigest() and facts["page_source_sha256"] == fixture.REVIEWED_PAGE
    with zipfile.ZipFile(io.BytesIO(made)) as z:
        assert sorted(z.namelist()) == ["fixture.py", "page.html"] and z.read("fixture.py") == code
        assert {i.date_time for i in z.infolist()} == {fixture.ZIP_TIME}          # no clock in the bytes
        neutered = z.read("page.html")
    assert neutered == fixture.neuter(page.decode()).encode() and hashlib.sha256(neutered).hexdigest() == facts["page_sha256"] and len(neutered) == facts["page_bytes"]
    # the packaged pair works as the function would run it: the handler reads page.html beside itself
    (tmp_path / "fixture.py").write_bytes(code)
    (tmp_path / "page.html").write_bytes(neutered)
    spec = importlib.util.spec_from_file_location("packaged_fixture", tmp_path / "fixture.py")
    packaged = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(packaged)
    got = packaged.handler({"rawPath": "/_wake/page", "requestContext": {"http": {"method": "GET"}}}, None)
    assert got["statusCode"] == 200 and got["body"].encode() == neutered and got["headers"]["X-Fixture"] == "unset"


def test_another_page_than_the_reviewed_one_is_not_packaged():
    with pytest.raises(ValueError, match="not the one reviewed"):
        fixture.package(PAGE.read_bytes() + b"\n", b"code")
