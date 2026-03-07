"""Tests for user correction cache (TR-404)."""

import json
import os
import tempfile

from backend.correction_cache import CorrectionCache, CorrectionEntry


def _tmp_cache() -> CorrectionCache:
    """Create a cache with a temporary file."""
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(path)  # start fresh
    return CorrectionCache(cache_file=path)


def test_store_and_lookup():
    cache = _tmp_cache()
    cache.store("pkm.example.com", "Material ID field", "input[name='material']")
    entry = cache.lookup("pkm.example.com", "Material ID field")
    assert entry is not None
    assert entry.successful_selector == "input[name='material']"
    assert entry.hits == 1  # lookup increments hits


def test_lookup_miss():
    cache = _tmp_cache()
    assert cache.lookup("pkm.example.com", "Nonexistent") is None


def test_case_insensitive_intent():
    cache = _tmp_cache()
    cache.store("app.com", "Click Login Button", "button#login")
    entry = cache.lookup("app.com", "click login button")
    assert entry is not None


def test_update_existing():
    cache = _tmp_cache()
    cache.store("app.com", "Save button", "button.save")
    cache.store("app.com", "Save button", "button#save-new")
    entry = cache.lookup("app.com", "Save button")
    assert entry.successful_selector == "button#save-new"
    assert entry.hits >= 2


def test_remove():
    cache = _tmp_cache()
    cache.store("app.com", "Field A", "input#a")
    assert cache.remove("app.com", "Field A") is True
    assert cache.lookup("app.com", "Field A") is None
    assert cache.remove("app.com", "Field A") is False


def test_persistence():
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    os.unlink(path)

    cache1 = CorrectionCache(cache_file=path)
    cache1.store("app.com", "Login", "button#login")
    del cache1

    cache2 = CorrectionCache(cache_file=path)
    entry = cache2.lookup("app.com", "Login")
    assert entry is not None
    assert entry.successful_selector == "button#login"
    os.unlink(path)


def test_list_entries():
    cache = _tmp_cache()
    cache.store("app1.com", "Field A", "input#a")
    cache.store("app2.com", "Field B", "input#b")
    cache.store("app1.com", "Field C", "input#c")

    all_entries = cache.list_entries()
    assert len(all_entries) == 3

    app1 = cache.list_entries(app_domain="app1.com")
    assert len(app1) == 2


def test_clear():
    cache = _tmp_cache()
    cache.store("app.com", "X", "input#x")
    cache.store("app.com", "Y", "input#y")
    cache.clear()
    assert cache.list_entries() == []


def test_eviction():
    cache = _tmp_cache()
    # Store MAX + 1 entries
    from backend.correction_cache import MAX_CACHE_ENTRIES
    for i in range(MAX_CACHE_ENTRIES + 5):
        cache.store("app.com", f"field_{i}", f"input#{i}")
    assert len(cache.list_entries()) == MAX_CACHE_ENTRIES


def test_entry_serialization():
    entry = CorrectionEntry("app.com", "Login Button", "button#login", "css")
    d = entry.to_dict()
    assert d["app_domain"] == "app.com"
    assert d["target_intent"] == "login button"

    restored = CorrectionEntry.from_dict(d)
    assert restored.cache_id == entry.cache_id
    assert restored.successful_selector == "button#login"
