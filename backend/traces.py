"""TestRobin Execution Trace Collector — stores run traces for LoRA fine-tuning (TR-603).

Captures completed execution runs as JSONL files for training data.
Each trace records: action sent, result received, timing, retries, and outcome.
"""

import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger("testrobin")

TRACES_DIR = Path(os.getenv("TESTROBIN_TRACES_DIR", "data/traces"))


def save_trace(run_dict: dict) -> str | None:
    """Save a completed execution run trace as a JSONL entry.

    Args:
        run_dict: Serialized ExecutionRun (from run.to_dict()).

    Returns:
        Path to the trace file, or None on error.
    """
    run_id = run_dict.get("run_id", "unknown")
    status = run_dict.get("status", "unknown")

    # Only save terminal runs (not pending/running). REQ-485: FAILED is terminal.
    # Lazy import keeps this low-level module free of any load-time coupling to the
    # heavier orchestrator; the shared predicate is the single source of truth.
    from backend.orchestrator import run_status_is_terminal
    if not run_status_is_terminal(status):
        return None

    try:
        TRACES_DIR.mkdir(parents=True, exist_ok=True)

        # One JSONL file per day for easy batching
        day = time.strftime("%Y-%m-%d")
        trace_file = TRACES_DIR / f"traces_{day}.jsonl"

        # Build compact trace record
        record = _build_trace_record(run_dict)

        with open(trace_file, "a") as f:
            f.write(json.dumps(record) + "\n")

        logger.info("Trace saved for run %s (%d steps) -> %s",
                     run_id, len(record.get("steps", [])), trace_file.name)
        return str(trace_file)

    except Exception as e:
        logger.error("Failed to save trace for run %s: %s", run_id, e)
        return None


def _build_trace_record(run_dict: dict) -> dict:
    """Build a compact trace record from a full run dict.

    Strips large fields (screenshots, DOM state) to keep traces manageable.
    Preserves: action sent, outcome, timing, retries — the data needed for LoRA.
    """
    steps = []
    for result in run_dict.get("results", []):
        step = {
            "step_number": result.get("step_number"),
            "status": result.get("status"),
            "action_type": _extract_action_type(result),
            "target": _extract_target(result),
            "value": _extract_value(result),
            "retries": result.get("retries", 0),
            "duration_ms": _calc_duration(result),
            "error": result.get("error"),
        }
        steps.append(step)

    return {
        "run_id": run_dict.get("run_id"),
        "session_id": run_dict.get("session_id"),
        "status": run_dict.get("status"),
        "total_steps": run_dict.get("total_steps", len(steps)),
        "started_at": run_dict.get("started_at"),
        "finished_at": run_dict.get("finished_at"),
        "summary": run_dict.get("summary", {}),
        "steps": steps,
        "collected_at": time.time(),
    }


def _extract_action_type(result: dict) -> str | None:
    """Extract action_type from action_sent."""
    action = result.get("action_sent") or {}
    return action.get("action_type")


def _extract_target(result: dict) -> str | None:
    """Extract target from action_sent."""
    action = result.get("action_sent") or {}
    return action.get("target")


def _extract_value(result: dict) -> str | None:
    """Extract value from action_sent."""
    action = result.get("action_sent") or {}
    return action.get("value")


def _calc_duration(result: dict) -> int | None:
    """Calculate step duration in milliseconds."""
    started = result.get("started_at")
    finished = result.get("finished_at")
    if started and finished:
        return int((finished - started) * 1000)
    return None


def get_trace(run_id: str) -> dict | None:
    """Look up a specific run trace by run_id.

    Searches recent trace files (last 7 days) for the run.
    """
    if not TRACES_DIR.exists():
        return None

    # Search recent files (newest first)
    files = sorted(TRACES_DIR.glob("traces_*.jsonl"), reverse=True)

    for trace_file in files[:7]:  # last 7 days
        try:
            with open(trace_file) as f:
                for line in f:
                    record = json.loads(line)
                    if record.get("run_id") == run_id:
                        return record
        except Exception as e:
            logger.debug("Error reading %s: %s", trace_file, e)

    return None


def export_traces(days: int = 7) -> list[dict]:
    """Export all traces from the last N days for training data.

    Returns list of trace records, newest first.
    """
    if not TRACES_DIR.exists():
        return []

    files = sorted(TRACES_DIR.glob("traces_*.jsonl"), reverse=True)
    records = []

    for trace_file in files[:days]:
        try:
            with open(trace_file) as f:
                for line in f:
                    record = json.loads(line)
                    records.append(record)
        except Exception as e:
            logger.debug("Error reading %s: %s", trace_file, e)

    return records


def trace_stats() -> dict:
    """Get statistics about collected traces."""
    if not TRACES_DIR.exists():
        return {"total_traces": 0, "total_steps": 0, "files": 0}

    files = list(TRACES_DIR.glob("traces_*.jsonl"))
    total_traces = 0
    total_steps = 0
    statuses = {}

    for trace_file in files:
        try:
            with open(trace_file) as f:
                for line in f:
                    record = json.loads(line)
                    total_traces += 1
                    total_steps += len(record.get("steps", []))
                    status = record.get("status", "unknown")
                    statuses[status] = statuses.get(status, 0) + 1
        except Exception:
            pass

    return {
        "total_traces": total_traces,
        "total_steps": total_steps,
        "files": len(files),
        "statuses": statuses,
    }
