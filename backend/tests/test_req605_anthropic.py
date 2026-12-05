"""REQ-605: TestRobin can run its model calls on Anthropic's Claude, chosen at deploy.

The provider layer (clauses 1, 3, 4): Anthropic resolves to its chat-completions endpoint with TestRobin's own
key, the agent's call shape goes out unchanged (tools, pictures, a token limit as max_tokens), a missing model or
key fails loudly, and the configuration id tells a Claude run from a GPT run. The deploy (clauses 1, 2, 4, 5):
deploy/aws/deploy-fargate.sh against the stand-in aws of test_req597_deploy_keys.py.
"""
from __future__ import annotations

import json
from unittest import mock

import pytest

from backend import execution_config, inference_provider as ip
from backend.tests.test_req597_deploy_keys import AGENTS, BASE, REQUIRED_NOW, DEPLOY, fake, run, task_secrets  # noqa: F401

KEYS = ("AGENT_PROVIDER", "AGENT_MODEL", "COMPILE_PROVIDER", "COMPILE_MODEL", "AGENT_REASONING_EFFORT",
        "COMPILE_REASONING_EFFORT", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in KEYS:
        monkeypatch.delenv(var, raising=False)


def _post(role, **kw):
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, json=kwargs["json"], headers=kwargs["headers"])
        return mock.Mock(status_code=200)

    with mock.patch.object(ip.requests, "post", side_effect=fake_post):
        ip.call_chat(role, [{"role": "user", "content": [
            {"type": "text", "text": "step"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA", "detail": "high"}}]}],
            tools=[{"type": "function", "function": {"name": "done"}}], **kw)
    return captured


# --- the provider layer ----------------------------------------------------------------------------------

def test_TC01_the_agent_on_claude_uses_anthropics_endpoint_and_key_with_the_agents_call_shape(monkeypatch):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    monkeypatch.setenv("AGENT_MODEL", "claude-opus-5-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-fake")
    c = _post("agent", max_completion_tokens=800)
    assert c["url"] == "https://api.anthropic.com/v1/chat/completions"
    assert c["headers"]["Authorization"] == "Bearer sk-ant-fake"
    assert c["json"]["model"] == "claude-opus-5-5"
    assert c["json"]["max_tokens"] == 800 and "max_completion_tokens" not in c["json"]
    assert c["json"]["tools"][0]["function"]["name"] == "done"
    assert c["json"]["messages"][0]["content"][1]["type"] == "image_url"  # the picture goes as it does to GPT


def test_TC02_the_compiler_on_claude_independently_of_the_agent(monkeypatch):
    monkeypatch.setenv("COMPILE_PROVIDER", "anthropic")
    monkeypatch.setenv("COMPILE_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-fake")
    assert _post("compile")["url"].startswith("https://api.anthropic.com/")
    assert _post("agent")["url"] == "https://api.openai.com/v1/chat/completions"  # the agent stays as it was


@pytest.mark.parametrize("model,key,needle", [("", "sk-ant-fake", "AGENT_MODEL"), ("claude-opus-5-5", "", "ANTHROPIC_API_KEY")])
def test_TC03_claude_without_a_model_or_without_the_key_fails_loudly(monkeypatch, model, key, needle):
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    if model: monkeypatch.setenv("AGENT_MODEL", model)
    if key: monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-fake")  # never a silent fallback to OpenAI
    with pytest.raises(RuntimeError, match=needle), mock.patch.object(ip.requests, "post") as post:
        ip.call_chat("agent", [{"role": "user", "content": "x"}])
    post.assert_not_called()


def test_TC04_the_configuration_id_tells_a_claude_run_from_a_gpt_run(monkeypatch):
    gpt = execution_config.describe()
    monkeypatch.setenv("AGENT_PROVIDER", "anthropic")
    monkeypatch.setenv("AGENT_MODEL", "claude-opus-5-5")
    claude = execution_config.describe()
    assert claude["agent_provider"] == "anthropic" and "claude-opus-5-5" in json.dumps(claude)
    assert execution_config.config_id(claude) != execution_config.config_id(gpt)
    assert "sk-ant" not in json.dumps(claude)


# --- the deploy ------------------------------------------------------------------------------------------

def _env(fake):
    return json.loads((fake / "taskdef.json").read_text())["containerDefinitions"][0]["environment"]


def test_TC05_a_deploy_with_the_agent_on_claude_gives_the_task_anthropics_key_and_the_model(fake):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS + ["ANTHROPIC_API_KEY"],
            AGENT_PROVIDER="anthropic", AGENT_MODEL="claude-opus-5-5")
    assert r.returncode == 0, r.stderr
    assert "ANTHROPIC_API_KEY" in task_secrets(fake) and "OPENAI_API_KEY" in task_secrets(fake)
    env = {e["name"]: e["value"] for e in _env(fake)}
    assert env["AGENT_PROVIDER"] == "anthropic" and env["AGENT_MODEL"] == "claude-opus-5-5"
    assert "COMPILE_PROVIDER" not in env  # the compiler stays as it was
    assert "sk-ant" not in (fake / "taskdef.json").read_text()  # the key by reference only


def test_TC06_a_deploy_with_the_compiler_on_claude(fake):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS + ["ANTHROPIC_API_KEY"],
            COMPILE_PROVIDER="anthropic", COMPILE_MODEL="claude-sonnet-5-5")
    assert r.returncode == 0, r.stderr
    env = {e["name"]: e["value"] for e in _env(fake)}
    assert env["COMPILE_PROVIDER"] == "anthropic" and env["COMPILE_MODEL"] == "claude-sonnet-5-5"
    assert env["AGENT_PROVIDER"] == "openai" and env["AGENT_MODEL"] == "gpt-5.4"
    assert task_secrets(fake).count("ANTHROPIC_API_KEY") == 1


def test_TC06b_agent_and_compiler_both_on_claude_carry_the_key_once(fake):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS + ["ANTHROPIC_API_KEY"], AGENT_PROVIDER="anthropic",
            AGENT_MODEL="claude-opus-5-5", COMPILE_PROVIDER="anthropic", COMPILE_MODEL="claude-opus-5-5")
    assert r.returncode == 0, r.stderr
    assert task_secrets(fake).count("ANTHROPIC_API_KEY") == 1


@pytest.mark.parametrize("env,needle", [
    ({"AGENT_PROVIDER": "anthropic"}, "needs AGENT_MODEL"),
    ({"COMPILE_PROVIDER": "anthropic"}, "needs COMPILE_MODEL"),
    ({"COMPILE_MODEL": "claude-opus-5-5"}, "needs COMPILE_PROVIDER"),
    ({"COMPILE_PROVIDER": "claud", "COMPILE_MODEL": "x"}, "not a provider TestRobin knows"),
])
def test_TC07_a_misconfigured_deploy_stops_before_registering_anything(fake, env, needle):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS + ["ANTHROPIC_API_KEY"], **env)
    assert r.returncode != 0 and needle in r.stderr
    assert not (fake / "taskdef.json").exists()


def test_TC07b_claude_chosen_but_its_key_not_in_ssm_stops_the_deploy(fake):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS, AGENT_PROVIDER="anthropic", AGENT_MODEL="claude-opus-5-5")
    assert r.returncode != 0 and "ANTHROPIC_API_KEY" in (r.stderr + r.stdout)
    assert not (fake / "taskdef.json").exists()


def test_TC08_without_the_choice_the_task_is_as_today(fake):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS + ["ANTHROPIC_API_KEY"])
    assert r.returncode == 0, r.stderr
    env = {e["name"]: e["value"] for e in _env(fake)}
    assert env["AGENT_PROVIDER"] == "openai" and env["AGENT_MODEL"] == "gpt-5.4"
    assert "COMPILE_PROVIDER" not in env and "COMPILE_MODEL" not in env
    assert task_secrets(fake) == BASE + REQUIRED_NOW + AGENTS      # REQ-594 b2.4: the credential and the pair, required
