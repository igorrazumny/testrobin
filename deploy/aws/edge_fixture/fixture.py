"""REQ-594 clause 6, step 6 part 3, the disposable half (the step 6 plan, section 3): the
inert function behind the disposable distribution. It stands in for an origin so that CloudFront's custom error
responses can be shown with a real page, and it can do nothing else: it reads no table, changes no service and wakes
nothing. Its role allows writing its own log and nothing more (the setup proves that).

It answers by the path alone and keeps no state. Only GET and HEAD are answered; anything else is 405.
  /_wake/page                  the waking page's neutered copy (page.html beside this file), 200, text/html
  /e/502, /e/503, /e/504       that status, with a known body; a suffix (/e/503/<token>) is allowed and ignored
  /ok                          200 with a known body; a suffix is allowed and ignored
  /flip/<threshold>/<token>    503 while this function's clock is before the scheduled threshold (epoch seconds),
                               200 from then on; a header says which
  anything else                404
Every answer carries X-Fixture (the run it belongs to, from the environment), X-Fixture-Answer (what this handler meant
to answer) and X-Fixture-Clock (this function's clock), so an answer of the fixture can be told from an error of the
integration around it. When CloudFront replaces an error by the custom page, the viewer sees the PAGE's headers, not
the error's: that is what the measuring relies on and says.

package() makes the function's code as the bytes of one zip, the same bytes for the same inputs: this file and the
neutered copy of exactly the page that was reviewed (its SHA-256 is pinned here; another page is refused until this
file is changed under review).

neuter() makes the page's copy: the waking page as it is, with its two URLs replaced by paths of this fixture that
answer 404, so the copy can be fetched and shown and its script can reach nothing that wakes anything.
"""
import hashlib
import io
import os
import re
import time
import zipfile
from pathlib import Path

RUN = os.environ.get("FIXTURE_RUN", "unset")
NO_STORE = "no-store"
BODIES = {"502": "fixture 502\n", "503": "fixture 503\n", "504": "fixture 504\n", "ok": "fixture ok\n",
          "before": "fixture flip before\n", "after": "fixture flip after\n", "404": "fixture nothing here\n", "405": "fixture GET and HEAD only\n"}
ERROR = re.compile(r"/e/(502|503|504)(?:/[A-Za-z0-9-]{1,64})?")
OK = re.compile(r"/ok(?:/[A-Za-z0-9-]{1,64})?")
FLIP = re.compile(r"/flip/([0-9]{10})/[A-Za-z0-9-]{1,64}")
PAGE_PATH = "/_wake/page"
STATUS_LINE, WAKE_LINE = '  var STATUS_URL = "/_wake/status";\n', '  var WAKE_URL = "/_wake";\n'
NEUTERED_STATUS, NEUTERED_WAKE = '  var STATUS_URL = "/fixture-no-status";\n', '  var WAKE_URL = "/fixture-no-wake";\n'


REVIEWED_PAGE = "a7b9f3db0eee71a3a12f26a3ed43b2601bfc3fbcf1f6760f981df19275b40a76"   # SHA-256 of deploy/aws/waking-page/index.html as reviewed
ZIP_TIME = (2026, 12, 1, 0, 0, 0)                   # a fixed time for both entries, so the zip's bytes do not change with the clock


def package(page_bytes, code_bytes):
    """(zip bytes, facts) of the function's code: fixture.py as given and page.html, the neutered copy of the reviewed
    page. facts holds the SHA-256 of the source page, of the neutered page and of the zip. ValueError when the page is
    not the reviewed one or cannot be neutered."""
    source = hashlib.sha256(page_bytes).hexdigest()
    if source != REVIEWED_PAGE:
        raise ValueError(f"the waking page is not the one reviewed for the fixture (SHA-256 {source}, reviewed {REVIEWED_PAGE})")
    neutered = neuter(page_bytes.decode("utf-8")).encode("utf-8")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        for name, data in (("fixture.py", code_bytes), ("page.html", neutered)):
            info = zipfile.ZipInfo(name, ZIP_TIME)
            info.external_attr = 0o644 << 16
            z.writestr(info, data)
    made = out.getvalue()
    return made, {"page_source_sha256": source, "page_sha256": hashlib.sha256(neutered).hexdigest(), "page_bytes": len(neutered),
                  "zip_sha256": hashlib.sha256(made).hexdigest()}


def neuter(page):
    """The page's text with exactly its two URL lines replaced; ValueError unless each occurs exactly once and no other
    mention of the wake paths as a script string is left."""
    if page.count(STATUS_LINE) != 1 or page.count(WAKE_LINE) != 1:
        raise ValueError("the waking page does not hold its two URL lines exactly once each")
    made = page.replace(STATUS_LINE, NEUTERED_STATUS).replace(WAKE_LINE, NEUTERED_WAKE)
    if re.search(r'"/_wake[^"]*"', made):
        raise ValueError("the neutered page still names a wake path in a script string")
    return made


def respond(status, answer, body, content_type="text/plain; charset=utf-8", now=None, head=False):
    """One answer. For HEAD the body is empty and everything else is as for the same GET;
    no Content-Length is set here, so none claims a length that is not sent."""
    return {"statusCode": status, "isBase64Encoded": False, "body": "" if head else body,
            "headers": {"Content-Type": content_type, "Cache-Control": NO_STORE, "X-Fixture": RUN, "X-Fixture-Answer": answer,
                        "X-Fixture-Clock": f"{time.time() if now is None else now:.3f}"}}


def handle(event, page, now):
    """The answer to one function-URL request. page() returns the neutered page's text; now is this function's clock."""
    try:
        http = (event.get("requestContext") or {}).get("http") or {}
        method, path = str(http.get("method") or "").upper(), str(event.get("rawPath") or "")
    except AttributeError:
        method, path = "", ""
    if method not in ("GET", "HEAD"):
        return respond(405, "405", BODIES["405"], now=now)
    head = method == "HEAD"
    if path == PAGE_PATH:
        return respond(200, "page", "" if head else page(), "text/html; charset=utf-8", now, head)
    found = ERROR.fullmatch(path)
    if found:
        return respond(int(found.group(1)), found.group(1), BODIES[found.group(1)], now=now, head=head)
    if OK.fullmatch(path):
        return respond(200, "ok", BODIES["ok"], now=now, head=head)
    found = FLIP.fullmatch(path)
    if found:
        side = "before" if now < int(found.group(1)) else "after"
        return respond(503 if side == "before" else 200, f"flip-{side}", BODIES[side], now=now, head=head)
    return respond(404, "404", BODIES["404"], now=now, head=head)


def handler(event, context):
    return handle(event, lambda: (Path(__file__).resolve().parent / "page.html").read_text(encoding="utf-8"), time.time())
