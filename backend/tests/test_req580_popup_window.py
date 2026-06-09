"""REQ-580 — structural guard for the popup test window + the connect() async-race fix.

Behavioral testing of a Chrome MV3 service worker (chrome.windows.create / WebSocket
lifecycle) needs a browser harness this repo doesn't have, so per the REQ-580 Testable
clause this is a STRUCTURAL assertion over extension/background.js: the fix must be present
and not silently reverted (a revert to type:"normal" re-introduces the managed-Chrome
window-consolidation abort; dropping the _connecting guard re-opens the duplicate-WebSocket
race). Same pattern as the REQ-577 CSS guard.
"""

import os
import re

_BG = os.path.join(os.path.dirname(__file__), "..", "..", "extension", "background.js")


def _src():
    with open(_BG, encoding="utf-8") as f:
        return f.read()


def _windows_create_block():
    """The body of the start_run chrome.windows.create({...}) call."""
    m = re.search(r"chrome\.windows\.create\(\{(.*?)\}\)", _src(), re.DOTALL)
    assert m, "chrome.windows.create({...}) for the test window not found"
    return m.group(1)


def test_test_window_is_popup_not_normal():
    body = _windows_create_block()
    assert re.search(r'type:\s*"popup"', body), "test window must be created as type:'popup'"
    assert 'type: "normal"' not in body, "test window must NOT be type:'normal' (managed-Chrome merge-windows abort)"


def test_popup_has_explicit_size():
    body = _windows_create_block()
    assert re.search(r"width:\s*1280", body) and re.search(r"height:\s*1024", body), \
        "popup must set explicit 1280x1024 (stable desktop-class viewport)"


def test_connect_race_guard_present():
    s = _src()
    assert "let _connecting = false" in s, "missing the _connecting module flag"
    assert re.search(r"if \(_connecting\) return;", s), "missing the synchronous _connecting guard in connect()"
    # the await getWsUrl() must sit INSIDE the guarded section: flag set true before the
    # await, cleared in a finally — so two concurrent callers can't each create a WebSocket.
    assert re.search(
        r"_connecting = true;.*await getWsUrl\(\).*ws = new WebSocket\(url\);.*finally\s*\{\s*_connecting = false;",
        s, re.DOTALL), "the await/ws-create must be wrapped by the _connecting guard + finally"


def test_version_bumped_in_lockstep():
    import json
    man = os.path.join(os.path.dirname(__file__), "..", "..", "extension", "manifest.json")
    content = os.path.join(os.path.dirname(__file__), "..", "..", "extension", "content.js")
    ver = json.load(open(man))["version"]
    assert ver == "0.1.0.45", f"manifest version should be 0.1.0.45, got {ver}"
    assert f'__testrobin_version = "{ver}"' in open(content, encoding="utf-8").read(), \
        "content.js __testrobin_version must match the manifest (REQ-470 skew detection)"
