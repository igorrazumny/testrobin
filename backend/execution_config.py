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


def describe():
    """Everything that decides how this process executes a test, with the model names included.
    Internal: it goes to the task's log, never into the report."""
    from backend import agent_orchestrator as ao
    return {
        "testrobin_version": testrobin_version(),
        "agent_provider": os.getenv("AGENT_PROVIDER", "openai").lower().strip(),
        "agent_model": os.getenv("AGENT_MODEL", "").strip() or "default",
        "compile_provider": os.getenv("COMPILE_PROVIDER", "openai").lower().strip(),
        "compile_model": os.getenv("COMPILE_MODEL", "").strip() or "default",
        "agent_system_prompt": hashlib.sha256(ao.AGENT_SYSTEM.encode("utf-8")).hexdigest()[:16],
        "max_step_iters": ao.MAX_STEP_ITERS,
        "screenshot_max_edge": ao.SCREENSHOT_MAX_EDGE,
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
