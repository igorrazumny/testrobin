"""REQ-580 — structural guard for the popup test window + the connect() async-race fix.

Behavioral testing of a Chrome MV3 service worker (chrome.windows.create / WebSocket
lifecycle) needs a browser harness this repo doesn't have, so per the REQ-580 Testable
clause this is a STRUCTURAL assertion over extension/background.js: the fix must be present
and not silently reverted (a revert to type:"normal" re-introduces the managed-Chrome
window-consolidation abort; dropping the _connecting guard re-opens the duplicate-WebSocket
race). Same pattern as the REQ-577 CSS guard. Regexes are whitespace-tolerant so a reformat
doesn't false-fail/false-pass.
"""

import json
import os
import re

_EXT = os.path.join(os.path.dirname(__file__), "..", "..", "extension")


def _read(name):
    with open(os.path.join(_EXT, name), encoding="utf-8") as f:
        return f.read()


def _windows_create_block():
    """The body of the start_run chrome.windows.create({...}) call."""
    m = re.search(r"chrome\.windows\.create\(\{(.*?)\}\)", _read("background.js"), re.DOTALL)
    assert m, "chrome.windows.create({...}) for the test window not found"
    return m.group(1)


def test_test_window_is_popup_not_normal():
    body = _windows_create_block()
    assert re.search(r'type:\s*"popup"', body), "test window must be created as type:'popup'"
    # whitespace-tolerant negative guard so a reformatted `type:"normal"` can't slip through
    assert not re.search(r'type:\s*"normal"', body), \
        "test window must NOT be type:'normal' (managed-Chrome merge-windows abort)"


def test_popup_has_explicit_size():
    body = _windows_create_block()
    assert re.search(r"width:\s*1280", body) and re.search(r"height:\s*1024", body), \
        "popup must set explicit 1280x1024 (stable desktop-class viewport)"


def test_connect_race_guard_present():
    s = _read("background.js")
    assert re.search(r"let\s+_connecting\s*=\s*false", s), "missing the _connecting module flag"
    assert re.search(r"if\s*\(_connecting\)\s*return;", s), "missing the synchronous _connecting guard in connect()"
    # the await getWsUrl() must sit INSIDE the guarded section: flag set true before the
    # await, cleared in a finally — so two concurrent callers can't each create a WebSocket.
    assert re.search(
        r"_connecting\s*=\s*true;.*await\s+getWsUrl\(\).*ws\s*=\s*new\s+WebSocket\(url\);.*finally\s*\{\s*_connecting\s*=\s*false;",
        s, re.DOTALL), "the await/ws-create must be wrapped by the _connecting guard + finally"


def test_version_bumped_in_lockstep():
    """REQ-470 skew detection: manifest version and content.js __testrobin_version must match.
    (Asserts lockstep, not a hardcoded value, so the test survives future bumps.)"""
    man_ver = json.loads(_read("manifest.json"))["version"]
    m = re.search(r'__testrobin_version\s*=\s*"([^"]+)"', _read("content.js"))
    assert m, "content.js __testrobin_version not found"
    assert m.group(1) == man_ver, \
        f"version skew: manifest {man_ver} != content.js {m.group(1)} (breaks REQ-470 skew detection)"
