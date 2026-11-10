"""REQ-594 phase 2, step 3: the waking page's POST carries the empty body's SHA-256, which Lambda behind CloudFront's
origin access control needs on a POST (wake plan revision 3, section 4), and the page's mock refuses a POST without it,
so the page's own checks (TC-REQ-594-W02 to W09) keep proving that the page sends it.
"""
import json
import shutil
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
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

# The page's own script, run in Node with stand-ins for the browser: every fetch is recorded; the status answers
# "asleep", so the page posts /_wake; timers never fire, so the run ends after the first poll and its post.
_RUNNER = r'''
const fs = require("fs");
const html = fs.readFileSync(process.argv[2], "utf8");
const script = html.slice(html.lastIndexOf("<script>") + 8, html.lastIndexOf("</script>"));
const calls = [];
const node = () => ({ textContent: "", hidden: false, style: {}, classList: { add() {}, remove() {} },
  setAttribute() {}, removeAttribute() {}, addEventListener() {}, focus() {}, firstElementChild: { style: {} } });
const document = { title: "", getElementById: node, querySelectorAll: () => [] };
const store = {};
const sessionStorage = { getItem: k => store[k] || null, setItem: (k, v) => { store[k] = v; }, removeItem: k => { delete store[k]; } };
const window = { name: "", AbortController };
const fetch = (url, opts) => {
  calls.push({ url, method: opts.method || "GET", cache: opts.cache, headers: opts.headers || {} });
  return Promise.resolve({ ok: true, json: () => Promise.resolve({ state: "asleep", since: null, expected_seconds: 90 }) });
};
const never = () => 0;
new Function("window", "document", "sessionStorage", "location", "fetch", "setTimeout", "clearTimeout",
             "setInterval", "clearInterval", script)(window, document, sessionStorage, { reload() {} }, fetch,
                                                     never, never, never, never);
setImmediate(() => setImmediate(() => console.log(JSON.stringify(calls))));
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_the_pages_post_carries_the_empty_bodys_hash(tmp_path):
    runner = tmp_path / "runner.js"
    runner.write_text(_RUNNER)
    out = subprocess.run(["node", str(runner), str(PAGE)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [
        {"url": "/_wake/status", "method": "GET", "cache": "no-store", "headers": {}},
        {"url": "/_wake", "method": "POST", "cache": "no-store", "headers": {"x-amz-content-sha256": EMPTY_SHA256}}]


def test_the_hash_is_the_empty_bodys_and_the_post_is_the_only_line_that_carries_it():
    import hashlib
    assert hashlib.sha256(b"").hexdigest() == EMPTY_SHA256
    lines = [line for line in PAGE.read_text(encoding="utf-8").splitlines() if "x-amz-content-sha256" in line]
    assert len(lines) == 1 and 'send(WAKE_URL, { method: "POST"' in lines[0] and EMPTY_SHA256 in lines[0]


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
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_the_mock_refuses_a_post_without_the_hash_or_with_a_body(mock):
    assert post(mock) == 403
    assert post(mock, {"x-amz-content-sha256": "0" * 64}) == 403
    assert post(mock, {"x-amz-content-sha256": EMPTY_SHA256}, b'{"x": 1}') == 403
    stats = json.loads(urllib.request.urlopen(mock + "/_mock/stats", timeout=5).read())
    assert stats["posts"] == 0 and stats["wakes"] == 0                        # none of them reached the wake
    assert post(mock, {"x-amz-content-sha256": EMPTY_SHA256}) == 202
    stats = json.loads(urllib.request.urlopen(mock + "/_mock/stats", timeout=5).read())
    assert stats["posts"] == 1 and stats["wakes"] == 1
