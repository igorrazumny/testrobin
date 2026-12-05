"""REQ-594: the waking page (deploy/aws/waking-page/index.html) by the wake commands' contract v .4, section 4 (step 6,
part 4 (c)): the body the page sends and that body's own hash, and the local mock (mock-wake.py), which refuses a POST
whose hash is not its body's own and counts only the page's body. The page's behaviour traced with the wake function's
handler is this suite's second part.
"""
import hashlib
import json
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PAGE = ROOT / "deploy" / "aws" / "waking-page" / "index.html"
MOCK = ROOT / "deploy" / "aws" / "waking-page" / "mock-wake.py"
BODY = b'{"wake":"page"}'
HASH = hashlib.sha256(BODY).hexdigest()


# --- the body and its hash ------------------------------------------------------------------------------------------

def test_the_pages_body_is_the_one_the_function_counts_and_its_hash_is_that_bodys_own():
    text = PAGE.read_text(encoding="utf-8")
    body = json.loads(re.search(r'var WAKE_BODY = (".*");', text).group(1))
    assert body.encode() == BODY == b'{"wake":"page"}'
    assert re.search(r'var WAKE_BODY_SHA256 = "([0-9a-f]{64})";', text).group(1) == HASH
    lines = [line for line in text.splitlines() if "x-amz-content-sha256" in line]
    assert len(lines) == 1 and '"x-amz-content-sha256": WAKE_BODY_SHA256' in lines[0]
    assert "location.reload(" not in text and text.count("location.replace(here())") == 2


# --- the local mock --------------------------------------------------------------------------------------------------

@pytest.fixture
def mock():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, str(MOCK), "--port", str(port), "--wake", "60"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/_mock/stats", timeout=1).read()
            break
        except OSError:
            time.sleep(0.05)
    yield base
    proc.terminate()
    proc.wait(timeout=5)


def post(base, headers=None, data=b""):
    request = urllib.request.Request(base + "/_wake", data=data, method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


def test_the_mock_refuses_a_wrong_hash_and_counts_only_the_pages_body(mock):
    assert post(mock)[0] == 403                                                  # no hash
    assert post(mock, {"x-amz-content-sha256": "0" * 64}, BODY)[0] == 403       # not the body's own
    other = b'{"wake": "page"}'
    status, answer = post(mock, {"x-amz-content-sha256": hashlib.sha256(other).hexdigest()}, other)
    assert status == 202 and answer["asked"] is False
    stats = json.loads(urllib.request.urlopen(mock + "/_mock/stats", timeout=5).read())
    assert stats["posts"] == 1 and stats["wakes"] == 0
    status, answer = post(mock, {"x-amz-content-sha256": HASH, "content-type": "application/json"}, BODY)
    assert status == 202 and answer["asked"] is True and answer["state"] == "waking"
    stats = json.loads(urllib.request.urlopen(mock + "/_mock/stats", timeout=5).read())
    assert stats["posts"] == 2 and stats["wakes"] == 1
