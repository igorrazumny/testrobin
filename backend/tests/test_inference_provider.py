"""REQ-434 unit tests for backend/inference_provider.py.

The helper is a thin URL+auth+model resolver — tests verify:
  1. Default resolution (no env vars set) gives openai + gpt-5.4 + OPENAI_API_KEY.
  2. Switching AGENT_PROVIDER routes to the right URL + key env.
  3. Unknown provider raises a loud RuntimeError (no silent fallback).
  4. Missing key for the configured provider raises (no silent fallback).
  5. The body has tools and the right max_tokens key per provider family.
  6. compile role is resolved independently from agent role.
"""

from __future__ import annotations

import os
from unittest import mock

import pytest

from backend import inference_provider as ip


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Strip all REQ-434 + key env vars before each test so cases are
    hermetic. Re-add per-test via monkeypatch."""
    for var in (
        "AGENT_PROVIDER", "AGENT_MODEL",
        "COMPILE_PROVIDER", "COMPILE_MODEL",
        "OPENAI_API_KEY", "DASHSCOPE_API_KEY", "REDPILL_API_KEY",
        "MOONSHOT_API_KEY", "COLDVAULT_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    yield


def test_default_agent_resolves_to_openai_gpt54(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-openai")
    cfg, model, key = ip._resolve("agent")
    assert cfg["url"] == "https://api.openai.com/v1/chat/completions"
    assert cfg["key_env"] == "OPENAI_API_KEY"
    assert model == "gpt-5.4"
    assert key == "sk-fake-openai"


def test_agent_provider_redpill_uses_redpill_url_and_key(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "redpill")
    monkeypatch.setenv("AGENT_MODEL", "phala/qwen3-vl-30b-a3b-instruct")
    monkeypatch.setenv("REDPILL_API_KEY", "rp-fake-key")
    cfg, model, key = ip._resolve("agent")
    assert "redpill.ai" in cfg["url"]
    assert cfg["key_env"] == "REDPILL_API_KEY"
    assert model == "phala/qwen3-vl-30b-a3b-instruct"
    assert key == "rp-fake-key"


def test_agent_provider_dashscope_uses_singapore_url(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    monkeypatch.setenv("AGENT_MODEL", "qwen2.5-vl-32b-instruct")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "ds-fake-key")
    cfg, model, key = ip._resolve("agent")
    assert "dashscope-intl.aliyuncs.com" in cfg["url"]
    assert "compatible-mode" in cfg["url"]
    assert cfg["key_env"] == "DASHSCOPE_API_KEY"
    assert model == "qwen2.5-vl-32b-instruct"
    assert key == "ds-fake-key"


def test_req541_agent_provider_platform_uses_coldvault_inference(monkeypatch):
    """REQ-541: AGENT_PROVIDER=platform routes to ColdVault Platform's
    inference endpoint, authed with COLDVAULT_API_KEY, model = capability
    alias (anthropic-opus). No native Anthropic key needed."""
    monkeypatch.setenv("AGENT_PROVIDER", "platform")
    monkeypatch.setenv("AGENT_MODEL", "anthropic-opus")
    monkeypatch.setenv("COLDVAULT_API_KEY", "cv-fake-key")
    cfg, model, key = ip._resolve("agent")
    assert cfg["url"] == "https://api.coldvault.ai/api/v1/inference"
    assert cfg["key_env"] == "COLDVAULT_API_KEY"
    assert model == "anthropic-opus"
    assert key == "cv-fake-key"


def test_req541_platform_body_uses_max_tokens_and_alias_model(monkeypatch):
    """REQ-541: platform is non-OpenAI, so call_chat must POST to the
    inference URL with max_tokens (not max_completion_tokens) and the
    alias model — the exact shape the live probe confirmed works."""
    monkeypatch.setenv("AGENT_PROVIDER", "platform")
    monkeypatch.setenv("AGENT_MODEL", "anthropic-opus")
    monkeypatch.setenv("COLDVAULT_API_KEY", "cv-fake-key")
    captured = {}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["json"] = kwargs["json"]
        captured["headers"] = kwargs["headers"]

        class _R:
            status_code = 200
        return _R()

    with mock.patch.object(ip.requests, "post", side_effect=fake_post):
        ip.call_chat(
            "agent",
            [{"role": "user", "content": "x"}],
            tools=[{"type": "function", "function": {"name": "click"}}],
            max_completion_tokens=500,
        )
    assert captured["url"] == "https://api.coldvault.ai/api/v1/inference"
    assert captured["json"]["model"] == "anthropic-opus"
    assert captured["json"]["max_tokens"] == 500
    assert "max_completion_tokens" not in captured["json"]
    assert captured["json"]["tools"]
    assert captured["headers"]["Authorization"] == "Bearer cv-fake-key"


def test_unknown_provider_raises_loudly(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "magicllm")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    with pytest.raises(RuntimeError, match="unknown AGENT_PROVIDER"):
        ip._resolve("agent")


def test_missing_key_raises_loudly_not_silent_fallback(monkeypatch):
    """No Silent Defaults — if user sets AGENT_PROVIDER=redpill but
    forgets to set REDPILL_API_KEY, we MUST NOT silently use OpenAI."""
    monkeypatch.setenv("AGENT_PROVIDER", "redpill")
    monkeypatch.setenv("AGENT_MODEL", "phala/qwen3-vl-30b-a3b-instruct")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-but-wrong-provider")
    # REDPILL_API_KEY intentionally unset.
    with pytest.raises(RuntimeError, match="REDPILL_API_KEY"):
        ip._resolve("agent")


def test_compile_role_independent_from_agent(monkeypatch):
    """Compiler and agent can use different providers in the same process."""
    monkeypatch.setenv("AGENT_PROVIDER", "redpill")
    monkeypatch.setenv("AGENT_MODEL", "phala/qwen3-vl-30b-a3b-instruct")
    monkeypatch.setenv("REDPILL_API_KEY", "rp-fake")
    # Compile stays default openai.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")

    a_cfg, a_model, _ = ip._resolve("agent")
    c_cfg, c_model, _ = ip._resolve("compile")

    assert "redpill" in a_cfg["url"]
    assert a_model == "phala/qwen3-vl-30b-a3b-instruct"
    assert "openai" in c_cfg["url"]
    assert c_model == "gpt-5.4"


def test_call_chat_builds_correct_body(monkeypatch):
    """call_chat must build an OpenAI-compat body and POST to the resolved URL."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        captured["timeout"] = timeout

        class FakeResp:
            status_code = 200
            text = ""
        return FakeResp()

    with mock.patch.object(ip.requests, "post", side_effect=fake_post):
        ip.call_chat(
            "agent",
            [{"role": "user", "content": "hi"}],
            tools=[{"type": "function"}],
            max_completion_tokens=500,
            timeout=42,
        )

    assert captured["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-fake"
    assert captured["json"]["model"] == "gpt-5.4"
    assert captured["json"]["messages"] == [{"role": "user", "content": "hi"}]
    assert captured["json"]["tools"] == [{"type": "function"}]
    assert captured["json"]["max_completion_tokens"] == 500
    assert captured["timeout"] == 42


def test_call_chat_translates_max_tokens_for_non_openai(monkeypatch):
    """REQ-434: previously sent BOTH
    max_completion_tokens AND max_tokens to non-OpenAI providers (defensive
    mirror), but strict OpenAI-compat layers may reject the unknown field
    with 400. Now: for non-OpenAI, translate to max_tokens and drop
    max_completion_tokens from the body entirely."""
    monkeypatch.setenv("AGENT_PROVIDER", "redpill")
    monkeypatch.setenv("AGENT_MODEL", "phala/qwen3-vl-30b-a3b-instruct")
    monkeypatch.setenv("REDPILL_API_KEY", "rp-fake")
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json

        class FakeResp:
            status_code = 200
            text = ""
        return FakeResp()

    with mock.patch.object(ip.requests, "post", side_effect=fake_post):
        ip.call_chat(
            "agent",
            [{"role": "user", "content": "hi"}],
            max_completion_tokens=200,
        )

    # Translated to max_tokens, NOT mirrored.
    assert captured["json"]["max_tokens"] == 200
    assert "max_completion_tokens" not in captured["json"]


def test_non_openai_provider_requires_explicit_model(monkeypatch):
    """REQ-434: if AGENT_PROVIDER=redpill but
    AGENT_MODEL is unset, raise loudly instead of silently defaulting
    to gpt-5.4 (which would 400 at Redpill)."""
    monkeypatch.setenv("AGENT_PROVIDER", "redpill")
    monkeypatch.setenv("REDPILL_API_KEY", "rp-fake")
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    with pytest.raises(RuntimeError, match="AGENT_MODEL"):
        ip._resolve("agent")


def test_redpill_missing_key_raises_with_provider_name(monkeypatch):
    """REQ-434: explicit coverage for non-OpenAI
    missing-key path. The error message must name REDPILL_API_KEY so
    operators know which secret to set, not the OpenAI key."""
    monkeypatch.setenv("AGENT_PROVIDER", "redpill")
    monkeypatch.setenv("AGENT_MODEL", "phala/qwen3-vl-30b-a3b-instruct")
    monkeypatch.delenv("REDPILL_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-do-not-use")  # decoy
    with pytest.raises(RuntimeError, match="REDPILL_API_KEY"):
        ip._resolve("agent")


def test_dashscope_missing_key_raises_with_provider_name(monkeypatch):
    """REQ-434: same coverage for DashScope path."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    monkeypatch.setenv("AGENT_MODEL", "qwen2.5-vl-32b-instruct")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="DASHSCOPE_API_KEY"):
        ip._resolve("agent")


def test_compile_provider_non_openai_routes_correctly(monkeypatch):
    """REQ-434: compiler can also be routed to a
    non-OpenAI provider. Resolves independently from agent role."""
    monkeypatch.setenv("COMPILE_PROVIDER", "redpill")
    monkeypatch.setenv("COMPILE_MODEL", "qwen/qwen3-30b-a3b-instruct-2507")
    monkeypatch.setenv("REDPILL_API_KEY", "rp-fake")
    cfg, model, key = ip._resolve("compile")
    assert "redpill.ai" in cfg["url"]
    assert model == "qwen/qwen3-30b-a3b-instruct-2507"
    assert key == "rp-fake"


def test_key_with_trailing_whitespace_is_stripped(monkeypatch):
    """REQ-434: Secret Manager file mounts often
    include a trailing newline. Authorization: Bearer <key>\\n breaks
    every provider with 401. Helper strips whitespace before use."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-with-newline\n")
    _cfg, _model, key = ip._resolve("agent")
    assert key == "sk-fake-with-newline"
    assert "\n" not in key


def test_key_only_whitespace_raises_loudly(monkeypatch):
    """REQ-434: a key value of just whitespace is
    indistinguishable from missing — raise loudly, don't proceed with
    an empty Authorization header."""
    monkeypatch.setenv("OPENAI_API_KEY", "   \n  ")
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        ip._resolve("agent")


def test_diag_handles_malformed_url():
    """diag() must not throw on malformed URLs — it's called from /health."""
    assert ip._host("not a url") == "<malformed>"
    assert ip._host("https://example.com/path") == "example.com"
    assert ip._host("") == "<malformed>"


def test_resolve_runtime_error_raises_in_call_chat_helper(monkeypatch):
    """REQ-434: corrected test scope. This test verifies
    the HELPER's behaviour — that call_chat raises RuntimeError BEFORE
    making any HTTP call when the provider is misconfigured. It does NOT
    test the orchestrator's catch path; that's covered by the existing
    `except Exception as exc:` wrappers in agent_orchestrator.py (lines
    497, 700, 1200 — confirmed by grep, but no orchestrator-side unit
    test exists). The orchestrator's behaviour under this RuntimeError is
    validated by the demo E2E acceptance test (TC-REQ-434-03)."""
    monkeypatch.setenv("AGENT_PROVIDER", "redpill")
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("REDPILL_API_KEY", raising=False)

    # call_chat propagates _resolve's RuntimeError. Importantly: no HTTP
    # call is attempted (no socket open, no requests.post side effect).
    with mock.patch.object(ip.requests, "post") as fake_post:
        with pytest.raises(RuntimeError, match="AGENT_MODEL"):
            ip.call_chat("agent", [{"role": "user", "content": "x"}])
        # Critical: verify no HTTP attempt was made on misconfig.
        fake_post.assert_not_called()


def test_call_chat_never_sends_both_max_keys_to_openai(monkeypatch):
    """REQ-434: a caller passing BOTH max_completion_tokens
    AND max_tokens must NOT result in both fields hitting OpenAI's API
    (defeats the single-field cleanup)."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json

        class FakeResp:
            status_code = 200
            text = ""
        return FakeResp()

    with mock.patch.object(ip.requests, "post", side_effect=fake_post):
        ip.call_chat(
            "agent",
            [{"role": "user", "content": "hi"}],
            max_completion_tokens=500,
            max_tokens=999,
        )

    # max_completion_tokens wins on OpenAI; max_tokens dropped.
    assert captured["json"]["max_completion_tokens"] == 500
    assert "max_tokens" not in captured["json"]


def test_diag_does_not_leak_keys(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "redpill")
    monkeypatch.setenv("AGENT_MODEL", "phala/qwen3-vl-30b-a3b-instruct")
    monkeypatch.setenv("REDPILL_API_KEY", "rp-super-secret-do-not-leak")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-also-secret")
    d = ip.diag()
    blob = repr(d)
    assert "rp-super-secret-do-not-leak" not in blob
    assert "sk-also-secret" not in blob
    assert "api.redpill.ai" in blob
    assert "phala/qwen3-vl-30b-a3b-instruct" in blob
