"""REQ-599: the agent's and the compiler's model calls carry the reasoning-effort setting the deploy gave,
and only then (backend/inference_provider.py, backend/execution_config.py, deploy/aws/deploy-fargate.sh).

Found 2026-11-08: gpt-6.1-terra refused our chat-completions call (function tools with its default reasoning
effort); every run aborted at its first step. The provider is a stand-in; the deploy runs against the
stand-in aws of test_req597_deploy_keys.py.
"""
import asyncio
import json
import logging
from unittest import mock

import pytest

import backend.agent_orchestrator as ao
import backend.inference_provider as ip
from backend import execution_config, report
from backend.evidence import EvidenceRecord
from backend.orchestrator import ExecutionRun, RunStatus
from backend.tests.test_req573_capture_semantics import PAGE, _cap
from backend.tests.test_req597_deploy_keys import BASE, DEPLOY, fake, run  # noqa: F401  (fake is a fixture)

TERRA_REFUSAL = ("Function tools with reasoning_effort are not supported for gpt-6.1-terra in /v1/chat/completions. "
                 "To use function tools, use /v1/responses or set reasoning_effort to 'none'.")


def _post_capture(monkeypatch, role="agent", **env):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    for k in ("AGENT_REASONING_EFFORT", "COMPILE_REASONING_EFFORT"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json

        class R:
            status_code = 200
            text = ""
        return R()
    with mock.patch.object(ip.requests, "post", side_effect=fake_post):
        ip.call_chat(role, [{"role": "user", "content": "hi"}], tools=[{"type": "function"}], max_completion_tokens=500)
    return captured["json"]


def test_clause1_the_call_carries_the_effort_only_when_the_deploy_set_it(monkeypatch):
    assert "reasoning_effort" not in _post_capture(monkeypatch)  # clause 4: unset, the body is as before
    assert _post_capture(monkeypatch, AGENT_REASONING_EFFORT="none")["reasoning_effort"] == "none"
    assert _post_capture(monkeypatch, AGENT_REASONING_EFFORT=" High ")["reasoning_effort"] == "high"
    # each role reads its own setting
    assert "reasoning_effort" not in _post_capture(monkeypatch, role="compile", AGENT_REASONING_EFFORT="none")
    assert _post_capture(monkeypatch, role="compile", COMPILE_REASONING_EFFORT="low")["reasoning_effort"] == "low"
    with pytest.raises(RuntimeError, match="REQ-599: AGENT_REASONING_EFFORT='maximum'"):
        _post_capture(monkeypatch, AGENT_REASONING_EFFORT="maximum")  # loud, never a silent default


def test_clause2_the_configuration_id_tells_the_settings_apart(monkeypatch):
    for k in ("AGENT_REASONING_EFFORT", "COMPILE_REASONING_EFFORT"):
        monkeypatch.delenv(k, raising=False)
    d = execution_config.describe()
    assert (d["agent_reasoning_effort"], d["compile_reasoning_effort"]) == ("provider default", "provider default")
    ids = {execution_config.config_id()}
    monkeypatch.setenv("AGENT_REASONING_EFFORT", "none")
    ids.add(execution_config.config_id())
    monkeypatch.setenv("COMPILE_REASONING_EFFORT", "low")
    ids.add(execution_config.config_id())
    assert len(ids) == 3 and execution_config.describe()["agent_reasoning_effort"] == "none"


def test_clause3_a_refused_call_is_logged_with_the_providers_message_and_ends_as_an_execution_error(monkeypatch, caplog):
    def refusing(role, messages, **k):
        class R:
            status_code = 400
            text = json.dumps({"error": {"message": TERRA_REFUSAL, "type": "invalid_request_error",
                                         "param": "reasoning_effort", "code": None}})

            def raise_for_status(self):
                raise ip.requests.HTTPError("400 Client Error: Bad Request for url: https://api.openai.com/v1/chat/completions")
        return R()

    async def fake_cap(*a, **k):
        return _cap(PAGE, 1.0)

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(ao, "_provider_call_chat", refusing)
    monkeypatch.setattr(ao, "_capture_screenshot", fake_cap)
    monkeypatch.setattr(ao.asyncio, "sleep", no_sleep)
    run_ = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1, "description": "Open", "user_text": "Open"}])

    async def ws_send(_m):
        return None
    with caplog.at_level(logging.WARNING):
        asyncio.run(ao.agent_execute_run(run_, ws_send, asyncio.Queue(), None))
    assert TERRA_REFUSAL[:80] in caplog.text  # the provider's own message, in the log
    assert run_.status == RunStatus.ABORTED and run_.status_message.startswith("AI call failed: 400")
    rd = run_.results[0].result_data
    assert rd["verification_method"] == "ai_error"
    rec = EvidenceRecord("r", "t", "s")
    ev = rec.add_step_evidence(run_.results[0].action_sent, {**rd, "status": rd["status"], "started_at": 1, "finished_at": 2})
    assert report.result_word(ev) == "Execution error"


def _taskdef_env(fake):
    td = json.loads((fake / "taskdef.json").read_text())
    return {e["name"]: e["value"] for e in td["containerDefinitions"][0]["environment"]}


def test_the_deploy_gives_the_task_the_effort_only_when_set(fake):
    r = run(fake, DEPLOY, ssm=BASE)
    assert r.returncode == 0, r.stderr
    env = _taskdef_env(fake)
    assert "AGENT_REASONING_EFFORT" not in env and "COMPILE_REASONING_EFFORT" not in env  # clause 4
    assert "reasoning effort provider default" in r.stdout
    r = run(fake, DEPLOY, ssm=BASE, AGENT_MODEL="gpt-6.1-terra", AGENT_REASONING_EFFORT="none", COMPILE_REASONING_EFFORT="low")
    assert r.returncode == 0, r.stderr
    env = _taskdef_env(fake)
    assert (env["AGENT_MODEL"], env["AGENT_REASONING_EFFORT"], env["COMPILE_REASONING_EFFORT"]) == ("gpt-6.1-terra", "none", "low")
    assert "reasoning effort none" in r.stdout


def test_the_deploy_refuses_an_effort_the_backend_would_refuse_before_any_aws_call(fake):
    r = run(fake, DEPLOY, ssm=BASE, AGENT_REASONING_EFFORT="maximum")
    assert r.returncode != 0 and "AGENT_REASONING_EFFORT=maximum is not one of none, low, medium, high" in r.stderr
    assert not (fake / "calls.jsonl").exists() and not (fake / "taskdef.json").exists()
