"""REQ-594 clause 6 as clarified 2026-11-10 (phase-2 plan revision 4, P4): the app answers none of 502, 503 and
504 itself. CloudFront chooses its error page by the status code alone, so from the cutover its waking page would
replace such an answer of an awake app, and a person would see "waking up" instead of the answer's message.

This guard reads the backend's source (not its tests) for a 502, 503 or 504 given as an answer's status: a keyword
argument, an HTTPException, a Response's positional status, a starlette constant, or one side of a conditional.
The answers that used to be 503 are checked by their own tests (test_req598_demo.py, test_req594_control.py).
"""
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
GATEWAY = r"50[234]"
PATTERNS = [re.compile(p) for p in (
    rf"status_code\s*=\s*{GATEWAY}\b",                         # status_code=503
    rf"\bstatus\s*=\s*{GATEWAY}\b",                            # status=503
    rf"HTTPException\(\s*(?:status_code\s*=\s*)?{GATEWAY}\b",  # HTTPException(503, ...)
    rf"\bHTTP_{GATEWAY}_",                                     # status.HTTP_503_SERVICE_UNAVAILABLE
    rf"Response\([^()]*,\s*{GATEWAY}\s*[,)]",                  # PlainTextResponse("...", 503)
    rf"\belse\s+{GATEWAY}\b",                                  # 200 if ok else 503
    rf"\b{GATEWAY}\s+if\b",                                    # 503 if failed else 200
)]


def offending_lines(text):
    return [line.strip() for line in text.splitlines() if any(p.search(line) for p in PATTERNS)]


def test_the_backend_answers_no_502_503_or_504_itself():
    found = {}
    for path in sorted(BACKEND.rglob("*.py")):
        if "tests" in path.relative_to(BACKEND).parts:
            continue
        lines = offending_lines(path.read_text(encoding="utf-8"))
        if lines:
            found[str(path.relative_to(BACKEND))] = lines
    assert found == {}, f"a 502, 503 or 504 answer would be replaced by CloudFront's waking page: {found}"


def test_the_guard_catches_every_form_it_names():
    for line in ('return JSONResponse(status_code=503, content={"error": NOT_SET_UP})',
                 "return refuse(UNAVAILABLE, status=503)",
                 'raise HTTPException(504, "late")', "raise HTTPException(status_code=502)",
                 "status.HTTP_503_SERVICE_UNAVAILABLE", 'PlainTextResponse("down", 503)',
                 'JSONResponse({"ready": ok}, status_code=200 if ok else 503)', "code = 503 if failed else 200"):
        assert offending_lines(line), line
    for line in ("retry_on = (429, 500, 502, 503, 504)  # the model's upstream answers", "timeout = 5030",
                 "return refuse(LIMIT, status=429, retry_after=60)", "JSONResponse({}, status_code=500)"):
        assert not offending_lines(line), line
