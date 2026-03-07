"""TestRobin User Correction Cache — learns from HITL interventions.

Caches successful element selectors from user corrections so that future
runs prefer known-good selectors over re-discovering elements.
"""

import json
import logging
import os
import time
import uuid

logger = logging.getLogger("testrobin")

# Default cache file path (overridable for tests)
CACHE_DIR = os.getenv("TESTROBIN_CACHE_DIR", os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "data"
))
CACHE_FILE = os.path.join(CACHE_DIR, "correction_cache.json")
MAX_CACHE_ENTRIES = 500


class CorrectionEntry:
    """A cached user correction for element grounding."""

    __slots__ = ("cache_id", "app_domain", "target_intent", "successful_selector",
                 "selector_type", "created_at", "hits", "last_used_at")

    def __init__(self, app_domain: str, target_intent: str,
                 successful_selector: str, selector_type: str = "css"):
        self.cache_id = str(uuid.uuid4())
        self.app_domain = app_domain
        self.target_intent = target_intent.lower().strip()
        self.successful_selector = successful_selector
        self.selector_type = selector_type
        self.created_at = time.time()
        self.hits = 0
        self.last_used_at = self.created_at

    def to_dict(self) -> dict:
        return {
            "cache_id": self.cache_id,
            "app_domain": self.app_domain,
            "target_intent": self.target_intent,
            "successful_selector": self.successful_selector,
            "selector_type": self.selector_type,
            "created_at": self.created_at,
            "hits": self.hits,
            "last_used_at": self.last_used_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "CorrectionEntry":
        entry = cls.__new__(cls)
        entry.cache_id = data.get("cache_id", str(uuid.uuid4()))
        entry.app_domain = data.get("app_domain", "")
        entry.target_intent = data.get("target_intent", "")
        entry.successful_selector = data.get("successful_selector", "")
        entry.selector_type = data.get("selector_type", "css")
        entry.created_at = data.get("created_at", time.time())
        entry.hits = data.get("hits", 0)
        entry.last_used_at = data.get("last_used_at", entry.created_at)
        return entry


class CorrectionCache:
    """Persistent cache of user corrections keyed by (app_domain, target_intent)."""

    def __init__(self, cache_file: str = CACHE_FILE):
        self._cache_file = cache_file
        self._entries: dict[str, CorrectionEntry] = {}
        self._load()

    def _cache_key(self, app_domain: str, target_intent: str) -> str:
        return f"{app_domain}|{target_intent.lower().strip()}"

    def lookup(self, app_domain: str, target_intent: str) -> CorrectionEntry | None:
        """Look up a cached correction. Returns None if not found."""
        key = self._cache_key(app_domain, target_intent)
        entry = self._entries.get(key)
        if entry:
            entry.hits += 1
            entry.last_used_at = time.time()
            # No save on read — hits/timestamps persisted on next store()
        return entry

    def store(self, app_domain: str, target_intent: str,
              successful_selector: str, selector_type: str = "css") -> CorrectionEntry:
        """Store a successful user correction."""
        key = self._cache_key(app_domain, target_intent)

        existing = self._entries.get(key)
        if existing:
            existing.successful_selector = successful_selector
            existing.selector_type = selector_type
            existing.hits += 1
            existing.last_used_at = time.time()
            self._save()
            return existing

        entry = CorrectionEntry(app_domain, target_intent,
                                successful_selector, selector_type)
        # Evict oldest entries if at capacity
        if len(self._entries) >= MAX_CACHE_ENTRIES:
            oldest_key = min(self._entries, key=lambda k: self._entries[k].last_used_at)
            del self._entries[oldest_key]

        self._entries[key] = entry
        self._save()
        logger.info("Cached correction: %s -> %s (%s)",
                    target_intent[:50], successful_selector[:50], app_domain)
        return entry

    def remove(self, app_domain: str, target_intent: str) -> bool:
        """Remove a cached correction. Returns True if found and removed."""
        key = self._cache_key(app_domain, target_intent)
        if key in self._entries:
            del self._entries[key]
            self._save()
            return True
        return False

    def list_entries(self, app_domain: str | None = None) -> list[dict]:
        """List cached corrections, optionally filtered by app_domain."""
        entries = self._entries.values()
        if app_domain:
            entries = [e for e in entries if e.app_domain == app_domain]
        return [e.to_dict() for e in sorted(entries, key=lambda e: -e.hits)]

    def clear(self):
        """Clear all cached corrections."""
        self._entries.clear()
        self._save()

    def _load(self):
        """Load cache from disk."""
        if not os.path.exists(self._cache_file):
            return
        try:
            with open(self._cache_file, "r") as f:
                data = json.load(f)
            for item in data:
                entry = CorrectionEntry.from_dict(item)
                key = self._cache_key(entry.app_domain, entry.target_intent)
                self._entries[key] = entry
            logger.info("Loaded %d correction cache entries", len(self._entries))
        except Exception as e:
            logger.warning("Failed to load correction cache: %s", e)

    def _save(self):
        """Save cache to disk."""
        try:
            os.makedirs(os.path.dirname(self._cache_file), exist_ok=True)
            with open(self._cache_file, "w") as f:
                json.dump([e.to_dict() for e in self._entries.values()], f, indent=2)
        except Exception as e:
            logger.warning("Failed to save correction cache: %s", e)


# Lazy-initialized global cache (not instantiated at import time)
_correction_cache: CorrectionCache | None = None


def get_correction_cache() -> CorrectionCache:
    """Get the global correction cache (lazy init)."""
    global _correction_cache
    if _correction_cache is None:
        _correction_cache = CorrectionCache()
    return _correction_cache
