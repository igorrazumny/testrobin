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


def test_diag_handles_malformed_url():
    """diag() must not throw on malformed URLs — it's called from /health."""
    assert ip._host("not a url") == "<malformed>"
    assert ip._host("https://example.com/path") == "example.com"
    assert ip._host("") == "<malformed>"


def test_extra_body_cannot_override_reserved_keys(monkeypatch):
    """REQ-434: extra_body must not silently overwrite
    model/messages/max_tokens — those are resolved by the helper and form
    the contract."""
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
            [{"role": "user", "content": "real"}],
            max_completion_tokens=500,
            extra_body={
                "model": "evil-override",
                "messages": [{"role": "user", "content": "evil"}],
                "max_tokens": 1,
                "max_completion_tokens": 1,
                "temperature": 0.5,  # non-reserved — should pass through
            },
        )

    # Reserved keys preserved from helper resolution, not overridden:
    assert captured["json"]["model"] == "gpt-5.4"
    assert captured["json"]["messages"] == [{"role": "user", "content": "real"}]
    assert captured["json"]["max_completion_tokens"] == 500
    assert "max_tokens" not in captured["json"]
    # Non-reserved extra_body keys pass through:
    assert captured["json"]["temperature"] == 0.5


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
