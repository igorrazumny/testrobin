"""REQ-470 — URL classification for injection_failed messages.

Tests `backend.main._classify_injection_failed_url` against the four
categories the WS handler routes by:
  - transient (empty URL, about:blank, about:*)
  - target_error (chrome://, devtools://, data:, etc.)
  - infra_error (valid http/https URLs)

Test (manual smoke is insufficient for pure
branching logic).
"""

import pytest

from backend.main import _classify_injection_failed_url


class TestTransient:
    """Empty URL or about:* — tab gone or REQ-062 startup state."""

    def test_empty_string_is_transient(self):
        assert _classify_injection_failed_url("") == "transient"

    def test_none_url_handled(self):
        # The test was previously misleading — it claimed to
        # exercise None but passed "". Fix: actually pass None, and update
        # the helper to handle it. The WS handler still
        # coerces via `msg.get("url") or ""` defensively.
        assert _classify_injection_failed_url(None) == "transient"

    def test_about_blank_is_transient(self):
        assert _classify_injection_failed_url("about:blank") == "transient"

    def test_about_newtab_is_transient(self):
        assert _classify_injection_failed_url("about:newtab") == "transient"

    def test_about_addons_is_transient(self):
        assert _classify_injection_failed_url("about:addons") == "transient"


class TestTargetError:
    """Restricted schemes — AI navigated to wrong page."""

    def test_chrome_settings_is_target_error(self):
        assert _classify_injection_failed_url("chrome://settings") == "target_error"

    def test_chrome_extensions_is_target_error(self):
        assert _classify_injection_failed_url("chrome://extensions") == "target_error"

    def test_chrome_extension_protocol_is_target_error(self):
        assert _classify_injection_failed_url(
            "chrome-extension://abc123/popup.html"
        ) == "target_error"

    def test_devtools_is_target_error(self):
        assert _classify_injection_failed_url("devtools://devtools/bundled/") == "target_error"

    def test_file_protocol_is_target_error(self):
        assert _classify_injection_failed_url("file:///etc/passwd") == "target_error"

    def test_view_source_is_target_error(self):
        assert _classify_injection_failed_url(
            "view-source:https://example.com"
        ) == "target_error"

    def test_data_url_is_target_error(self):
        # data: must be in the restricted list.
        assert _classify_injection_failed_url(
            "data:text/html,<h1>hi</h1>"
        ) == "target_error"

    def test_blob_url_is_target_error(self):
        # Blob: URLs are programmatically created object URLs;
        # AI shouldn't be navigating to them. Without explicit handling
        # they'd default to infra_error and abort runs (REQ-459 PR 3).
        assert _classify_injection_failed_url(
            "blob:https://example.com/uuid"
        ) == "target_error"

    def test_javascript_scheme_is_target_error(self):
        # JS-in-URL-bar is AI mistake territory. Was previously
        # in TestEdgeCases as defaulting to infra_error; now explicit.
        assert _classify_injection_failed_url("javascript:void(0)") == "target_error"


class TestInfraError:
    """Valid HTTP(S) URLs — real infra failure after retries."""

    def test_http_is_infra_error(self):
        assert _classify_injection_failed_url("http://example.com") == "infra_error"

    def test_https_is_infra_error(self):
        assert _classify_injection_failed_url("https://example.com") == "infra_error"

    def test_https_with_path_is_infra_error(self):
        assert _classify_injection_failed_url(
            "https://docs.google.com/forms/d/abc/viewform"
        ) == "infra_error"

    def test_localhost_is_infra_error(self):
        # localhost during dev is still a valid page — infra failure means
        # something else broke (network, CSP false positive, etc.)
        assert _classify_injection_failed_url("http://localhost:8080/") == "infra_error"


class TestEdgeCases:
    """Defensive checks for unusual inputs."""

    def test_url_with_unicode_is_infra_error(self):
        # Internationalized domain names should classify as valid URLs
        assert _classify_injection_failed_url("https://例え.test/") == "infra_error"

    def test_very_long_url_is_handled(self):
        long_url = "https://example.com/" + "a" * 10000
        assert _classify_injection_failed_url(long_url) == "infra_error"

    # NOTE: blob: and javascript: were moved to TestTargetError after they were
    # explicitly added to _INJECTION_FAILED_RESTRICTED_SCHEMES.
