"""REQ-434: pluggable inference provider for TestRobin's agent + compiler.

Routes every OpenAI-compat /chat/completions call through one helper so we
can toggle between OpenAI (default — GPT-5.4), DashScope (Alibaba Qwen), and
Redpill (Qwen3-VL / Kimi-VL / etc., including `phala/` TEE-hosted variants)
via env vars. Every provider here speaks OpenAI's wire protocol; the only
differences are endpoint URL and which env var holds the key.

Configuration (read at call time, not import time, so deploys can flip
without rebuilds):

    AGENT_PROVIDER   default openai   — picks vision/agent endpoint+key
    AGENT_MODEL      default gpt-5.4 (only when AGENT_PROVIDER=openai)
    COMPILE_PROVIDER default openai   — picks compiler endpoint+key
    COMPILE_MODEL    default gpt-5.4 (only when COMPILE_PROVIDER=openai)

Non-OpenAI providers require their {ROLE}_MODEL env var to
be set explicitly — there is no implicit cross-provider default. A user who
sets AGENT_PROVIDER=redpill but forgets AGENT_MODEL now gets a loud
RuntimeError instead of a confusing 400 from the provider.

Environment variables for keys (one per provider):

    openai     → OPENAI_API_KEY
    dashscope  → DASHSCOPE_API_KEY
    redpill    → REDPILL_API_KEY

If the configured provider's key is missing, raises RuntimeError loudly
rather than falling back silently (no silent defaults).
"""

from __future__ import annotations

import os
from typing import Any

import requests

# --- Provider registry ---------------------------------------------------

PROVIDERS: dict[str, dict[str, str]] = {
    "openai": {
        "url": "https://api.openai.com/v1/chat/completions",
        "key_env": "OPENAI_API_KEY",
    },
    "dashscope": {
        # Alibaba Cloud DashScope, Singapore region, OpenAI-compat mode.
        # Same payload shape as OpenAI for chat + vision (image_url content).
        "url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1/chat/completions",
        "key_env": "DASHSCOPE_API_KEY",
    },
    "redpill": {
        # Redpill aggregator. Models prefixed `phala/` route to Phala
        # Network's TEE-hosted inference (encrypted by default). Same
        # OpenAI-compat wire protocol — verified 2026-05-25 with a 1px
        # image probe against phala/qwen3-vl-30b-a3b-instruct.
        "url": "https://api.redpill.ai/v1/chat/completions",
        "key_env": "REDPILL_API_KEY",
    },
}


def _resolve(role: str) -> tuple[dict[str, str], str, str]:
    """Pick (provider_cfg, model, api_key) for `role` ∈ {agent, compile}.

    Raises RuntimeError loudly if the configured provider's key env var is
    unset — silent fallback to OpenAI would mask drift and corrupt audit.

    REQ-434: if the caller picks a non-OpenAI provider
    but forgets to set {ROLE}_MODEL, do NOT silently default to gpt-5.4
    (which would fail at the provider with a confusing 400). Raise loudly
    so the misconfiguration is obvious. OpenAI default stays — that's the
    existing prod path and gpt-5.4 is the right default there.
    """
    role_upper = role.upper()
    provider = os.getenv(f"{role_upper}_PROVIDER", "openai").lower().strip()
    model = os.getenv(f"{role_upper}_MODEL", "").strip()

    cfg = PROVIDERS.get(provider)
    if cfg is None:
        raise RuntimeError(
            f"REQ-434: unknown {role_upper}_PROVIDER={provider!r}; "
            f"valid choices: {sorted(PROVIDERS.keys())}"
        )

    if not model:
        if provider == "openai":
            model = "gpt-5.4"
        else:
            raise RuntimeError(
                f"REQ-434: {role_upper}_PROVIDER={provider} requires "
                f"{role_upper}_MODEL to be set explicitly (no implicit "
                "default outside openai)"
            )

    api_key = os.getenv(cfg["key_env"])
    if not api_key:
        raise RuntimeError(
            f"REQ-434: {role_upper}_PROVIDER={provider} requires "
            f"{cfg['key_env']} to be set in the environment"
        )

    return cfg, model, api_key


def call_chat(
    role: str,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    max_completion_tokens: int | None = None,
    max_tokens: int | None = None,
    timeout: float = 60.0,
    extra_body: dict[str, Any] | None = None,
) -> requests.Response:
    """Synchronous OpenAI-compatible chat completion.

    `role` selects which env-var pair drives provider/model resolution:
        "agent"   → AGENT_PROVIDER / AGENT_MODEL
        "compile" → COMPILE_PROVIDER / COMPILE_MODEL

    Returns the raw requests.Response so existing callers can keep doing
    status_code / raise_for_status / .json() the way they already do.

    `tools` is OpenAI's function-calling tool array. OpenAI accepts it
    natively; DashScope (Qwen) supports it in compat mode but coverage
    varies by model; Redpill passes it through to the underlying model.
    Tool-call success on Qwen3-VL is an open question this REQ exists to
    answer — failures surface here as the caller's existing error path.

    `max_completion_tokens` is the OpenAI parameter name (new style).
    `max_tokens` is the legacy name some providers still want. If the
    caller passes one we pick the right key based on provider so the
    same call site works across providers.
    """
    cfg, model, api_key = _resolve(role)

    # REQ-434: canonicalize the token-limit kwargs first
    # so a caller passing BOTH max_completion_tokens AND max_tokens cannot
    # send both fields to OpenAI (which would defeat the cleanup).
    # If both are provided, max_completion_tokens wins for OpenAI and
    # max_tokens is dropped; for non-OpenAI both translate to max_tokens.
    is_openai = cfg["key_env"] == "OPENAI_API_KEY"
    body: dict[str, Any] = {"model": model, "messages": messages}

    # REQ-434: apply extra_body BEFORE the reserved-key
    # writes so callers cannot overwrite model/messages/max_*. Reserved
    # keys are then re-asserted from resolved values, making the helper's
    # routing guarantee non-bypassable (no silent default — a caller who
    # tries to override sees their override get dropped, not honoured).
    RESERVED = {"model", "messages", "max_completion_tokens", "max_tokens"}
    if extra_body:
        for k, v in extra_body.items():
            if k in RESERVED:
                continue  # silently dropped — call_chat's args are the contract
            body[k] = v

    if tools is not None:
        body["tools"] = tools

    if is_openai:
        # Prefer max_completion_tokens (new style) when present; otherwise
        # accept legacy max_tokens. Never send both.
        if max_completion_tokens is not None:
            body["max_completion_tokens"] = max_completion_tokens
        elif max_tokens is not None:
            body["max_tokens"] = max_tokens
    else:
        # Non-OpenAI: every limit translates to max_tokens. max_completion_tokens
        # is dropped from the body to avoid strict-compat 400s.
        cap = max_completion_tokens if max_completion_tokens is not None else max_tokens
        if cap is not None:
            body["max_tokens"] = cap

    return requests.post(
        cfg["url"],
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=body,
        timeout=timeout,
    )


def _host(url: str) -> str:
    """Extract host from URL defensively. Returns "<malformed>" rather than
    raising on malformed URLs — diag() is called from /health and must not
    crash the endpoint."""
    try:
        from urllib.parse import urlparse
        host = urlparse(url).netloc or "<malformed>"
        return host
    except Exception:
        return "<malformed>"


def diag() -> dict[str, str]:
    """Diagnostic summary for /health and startup logs — what providers
    are configured for this process? Does NOT echo keys."""
    out: dict[str, str] = {}
    for role in ("agent", "compile"):
        try:
            cfg, model, _ = _resolve(role)
            out[role] = f"{_host(cfg['url'])} model={model}"
        except RuntimeError as exc:
            out[role] = f"misconfigured: {exc}"
    return out
