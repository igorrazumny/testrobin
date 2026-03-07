"""TestRobin LoRA Fine-tuning Pipeline — converts traces to training data (TR-604).

Transforms execution traces into training examples for fine-tuning
the vision grounding model. Each example pairs:
- Input: screenshot description + target element description
- Output: coordinates (x, y) + confidence + element type

Exports in JSONL format compatible with OpenAI fine-tuning API.
"""

import json
import logging
import os
import time
from pathlib import Path

from backend.traces import TRACES_DIR, export_traces

logger = logging.getLogger("testrobin")

DATASET_DIR = Path(os.getenv("TESTROBIN_DATASET_DIR", "data/datasets"))


def build_training_dataset(days: int = 30, min_steps: int = 3) -> dict:
    """Convert execution traces into a LoRA training dataset.

    Args:
        days: Number of days of traces to include.
        min_steps: Minimum steps in a run to be included.

    Returns:
        Dict with 'dataset_path', 'total_examples', 'stats'.
    """
    traces = export_traces(days=days)

    if not traces:
        return {"error": "No traces available for training", "total_examples": 0}

    examples = []
    stats = {"passed": 0, "failed": 0, "skipped": 0, "total_runs": 0}

    for trace in traces:
        steps = trace.get("steps", [])
        if len(steps) < min_steps:
            continue

        stats["total_runs"] += 1
        run_examples = _trace_to_examples(trace)
        examples.extend(run_examples)

        for ex in run_examples:
            label = ex.get("label", "unknown")
            if label in stats:
                stats[label] += 1

    if not examples:
        return {"error": "No valid training examples", "total_examples": 0, "stats": stats}

    # Write dataset
    dataset_path = _save_dataset(examples)

    return {
        "dataset_path": str(dataset_path),
        "total_examples": len(examples),
        "stats": stats,
    }


def _trace_to_examples(trace: dict) -> list[dict]:
    """Convert a single trace into training examples.

    Each step becomes one training example with:
    - prompt: target description + action context
    - completion: outcome (success/failure) + action details
    - label: passed/failed (for dataset statistics)
    """
    examples = []
    run_id = trace.get("run_id", "unknown")

    for step in trace.get("steps", []):
        status = step.get("status")
        if status in ("skipped",):
            continue

        target = step.get("target") or ""
        action_type = step.get("action_type") or ""
        value = step.get("value")
        duration = step.get("duration_ms")
        retries = step.get("retries", 0)
        error = step.get("error")

        # Build training prompt (what the model sees)
        prompt = _build_prompt(target, action_type, value)

        # Build completion (what the model should learn)
        completion = _build_completion(status, target, action_type, duration, retries, error)

        example = {
            "messages": [
                {"role": "system", "content": "You are a UI automation grounding model. "
                 "Given an element description and action, predict the outcome."},
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": completion},
            ],
            "label": "passed" if status == "passed" else "failed",
            "metadata": {
                "run_id": run_id,
                "step_number": step.get("step_number"),
                "action_type": action_type,
                "retries": retries,
            },
        }
        examples.append(example)

    return examples


def _build_prompt(target: str, action_type: str, value: str | None) -> str:
    """Build the training prompt for a step."""
    parts = [f"Action: {action_type}"]
    if target:
        parts.append(f"Target: {target}")
    if value:
        parts.append(f"Value: {value}")
    return "\n".join(parts)


def _build_completion(
    status: str, target: str, action_type: str,
    duration: int | None, retries: int, error: str | None
) -> str:
    """Build the training completion (expected output)."""
    result = {"status": status, "action_type": action_type, "target": target}

    if duration is not None:
        result["duration_ms"] = duration
    if retries > 0:
        result["retries"] = retries
    if error:
        result["error"] = error

    return json.dumps(result)


def _save_dataset(examples: list[dict]) -> Path:
    """Save training examples as JSONL file."""
    DATASET_DIR.mkdir(parents=True, exist_ok=True)

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    dataset_path = DATASET_DIR / f"training_{timestamp}.jsonl"

    with open(dataset_path, "w") as f:
        for example in examples:
            # Write OpenAI fine-tuning format (messages only)
            record = {"messages": example["messages"]}
            f.write(json.dumps(record) + "\n")

    logger.info("Training dataset saved: %s (%d examples)", dataset_path, len(examples))
    return dataset_path


def get_dataset_info() -> dict:
    """Get information about available training datasets."""
    if not DATASET_DIR.exists():
        return {"datasets": [], "total_examples": 0}

    datasets = []
    total = 0

    for f in sorted(DATASET_DIR.glob("training_*.jsonl"), reverse=True):
        count = sum(1 for _ in open(f))
        size_kb = f.stat().st_size / 1024
        datasets.append({
            "path": str(f),
            "name": f.name,
            "examples": count,
            "size_kb": round(size_kb, 1),
            "created": f.stat().st_mtime,
        })
        total += count

    return {"datasets": datasets, "total_examples": total}


def validate_dataset(dataset_path: str) -> dict:
    """Validate a training dataset for fine-tuning readiness.

    Checks: format correctness, message structure, minimum size.
    """
    path = Path(dataset_path)
    if not path.exists():
        return {"valid": False, "error": f"File not found: {dataset_path}"}

    errors = []
    total = 0
    has_system = 0
    has_user = 0
    has_assistant = 0

    try:
        with open(path) as f:
            for i, line in enumerate(f, 1):
                total += 1
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    errors.append(f"Line {i}: invalid JSON")
                    continue

                messages = record.get("messages", [])
                if not messages:
                    errors.append(f"Line {i}: missing messages")
                    continue

                roles = [m.get("role") for m in messages]
                if "system" in roles:
                    has_system += 1
                if "user" in roles:
                    has_user += 1
                if "assistant" in roles:
                    has_assistant += 1

                if "user" not in roles or "assistant" not in roles:
                    errors.append(f"Line {i}: missing user or assistant message")

    except Exception as e:
        return {"valid": False, "error": str(e)}

    if total < 10:
        errors.append(f"Dataset too small: {total} examples (minimum 10)")

    return {
        "valid": len(errors) == 0,
        "total_examples": total,
        "has_system": has_system,
        "has_user": has_user,
        "has_assistant": has_assistant,
        "errors": errors[:20],  # cap error list
    }
