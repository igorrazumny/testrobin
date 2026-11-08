"""REQ-573 (amended 2026-11-07), clauses 1, 6 and 7: the execution configuration of this process.

The evidence report names TestRobin's version and an execution-configuration id, never the AI
model. The id is a digest of what decides how a test is executed in this process: the AI
provider and models, the agent's system prompt, the engine's settings and the headless viewport.
At startup the task's log records the id with its full description, so an auditor with controlled
access can resolve the id a report names to the configuration that ran; a public report cannot.
"""
import hashlib
import json
import os
from pathlib import Path

_VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"


def testrobin_version():
    """The version stamped into the image (VERSION at the repo root), "dev" outside an image."""
    return _VERSION_FILE.read_text().strip() if _VERSION_FILE.exists() else "dev"


def _model(role):
    """The model that answers for `role` (agent or compile), resolved as backend.inference_provider._resolve
    does: the configured name, else the provider layer's documented default for OpenAI, else unresolved."""
    model = os.getenv(f"{role.upper()}_MODEL", "").strip()
    if model:
        return model
    provider = os.getenv(f"{role.upper()}_PROVIDER", "openai").lower().strip()
    return "gpt-5.4" if provider == "openai" else "unresolved: no model configured for this provider"


def describe():
    """Everything that decides how this process executes a test, with the resolved model names and the
    engine's effective settings (capture retries, frame-difference thresholds, AI-call retries, the loop
    bounds). Internal: it goes to the task's log, never into the report."""
    from backend import agent_orchestrator as ao
    return {
        "testrobin_version": testrobin_version(),
        "agent_provider": os.getenv("AGENT_PROVIDER", "openai").lower().strip(),
        "agent_model": _model("agent"),
        "compile_provider": os.getenv("COMPILE_PROVIDER", "openai").lower().strip(),
        "compile_model": _model("compile"),
        # REQ-599: the reasoning effort each role's calls carry ("provider default" when the deploy set none)
        "agent_reasoning_effort": os.getenv("AGENT_REASONING_EFFORT", "").strip().lower() or "provider default",
        "compile_reasoning_effort": os.getenv("COMPILE_REASONING_EFFORT", "").strip().lower() or "provider default",
        "agent_system_prompt": hashlib.sha256(ao.AGENT_SYSTEM.encode("utf-8")).hexdigest()[:16],
        "max_step_iters": ao.MAX_STEP_ITERS,
        "screenshot_max_edge": ao.SCREENSHOT_MAX_EDGE,
        "engine": {  # the effective values, as the module resolved them from the environment
            "capture_retries": ao.CAPTURE_RETRIES,
            "ai_call_max_retries": ao.AI_CALL_MAX_RETRIES,
            "ai_call_retry_base_s": ao.AI_CALL_RETRY_BASE_S,
            "frame_diff_intensity": ao.FRAME_DIFF_INTENSITY,
            "frame_diff_fraction_tol": ao.FRAME_DIFF_FRACTION_TOL,
            "scroll_stable_max_frames": ao.SCROLL_STABLE_MAX_FRAMES,
            "scroll_stable_interval_s": ao.SCROLL_STABLE_INTERVAL_S,
            "pointer_dwell_s": ao.POINTER_DWELL_S,
        },
        "generate_overview": os.getenv("TESTROBIN_GENERATE_OVERVIEW", "true").lower() not in ("false", "0", "no"),
    }


def config_id(description=None):
    """The execution-configuration id a report names: a short digest of describe()."""
    d = description if description is not None else describe()
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode("utf-8")).hexdigest()[:12]


def startup_line():
    """The log line that lets an auditor resolve the id: `REQ-573: execution configuration <id> = {...}`."""
    d = describe()
    return f"REQ-573: execution configuration {config_id(d)} = {json.dumps(d, sort_keys=True)}"
