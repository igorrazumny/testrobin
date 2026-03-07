"""Tests for LoRA fine-tuning pipeline (TR-604)."""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from backend.lora_pipeline import (
    _build_completion,
    _build_prompt,
    _trace_to_examples,
    build_training_dataset,
    get_dataset_info,
    validate_dataset,
)


def _sample_trace():
    return {
        "run_id": "run-lora-1",
        "session_id": "session-1",
        "status": "completed",
        "steps": [
            {
                "step_number": 1,
                "status": "passed",
                "action_type": "click",
                "target": "Save button",
                "value": None,
                "retries": 0,
                "duration_ms": 1500,
                "error": None,
            },
            {
                "step_number": 2,
                "status": "failed",
                "action_type": "type",
                "target": "Material ID",
                "value": "MAT-001",
                "retries": 2,
                "duration_ms": 5000,
                "error": "element_not_found",
            },
            {
                "step_number": 3,
                "status": "skipped",
                "action_type": "verify",
                "target": "Success message",
                "value": None,
                "retries": 0,
                "duration_ms": None,
                "error": "Run aborted",
            },
        ],
    }


# --- Prompt/completion building ---


def test_build_prompt():
    prompt = _build_prompt("Save button", "click", None)
    assert "click" in prompt
    assert "Save button" in prompt


def test_build_prompt_with_value():
    prompt = _build_prompt("Material ID", "type", "MAT-001")
    assert "MAT-001" in prompt
    assert "type" in prompt


def test_build_completion_passed():
    comp = _build_completion("passed", "Save", "click", 1500, 0, None)
    data = json.loads(comp)
    assert data["status"] == "passed"
    assert data["duration_ms"] == 1500


def test_build_completion_failed():
    comp = _build_completion("failed", "Field", "type", 5000, 2, "not_found")
    data = json.loads(comp)
    assert data["status"] == "failed"
    assert data["retries"] == 2
    assert data["error"] == "not_found"


# --- Trace to examples ---


def test_trace_to_examples():
    trace = _sample_trace()
    examples = _trace_to_examples(trace)
    # Should have 2 examples (skipped steps excluded)
    assert len(examples) == 2
    assert examples[0]["label"] == "passed"
    assert examples[1]["label"] == "failed"


def test_trace_to_examples_has_messages():
    trace = _sample_trace()
    examples = _trace_to_examples(trace)
    for ex in examples:
        assert "messages" in ex
        roles = [m["role"] for m in ex["messages"]]
        assert "system" in roles
        assert "user" in roles
        assert "assistant" in roles


def test_trace_to_examples_metadata():
    trace = _sample_trace()
    examples = _trace_to_examples(trace)
    assert examples[0]["metadata"]["run_id"] == "run-lora-1"
    assert examples[0]["metadata"]["action_type"] == "click"


# --- Build dataset ---


def test_build_dataset_no_traces():
    with patch("backend.lora_pipeline.export_traces", return_value=[]):
        result = build_training_dataset()
        assert "error" in result
        assert result["total_examples"] == 0


def test_build_dataset_with_traces():
    traces = [_sample_trace()]
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.lora_pipeline.export_traces", return_value=traces), \
             patch("backend.lora_pipeline.DATASET_DIR", Path(tmpdir)):
            result = build_training_dataset(days=7, min_steps=2)
            assert result["total_examples"] == 2
            assert "dataset_path" in result
            assert Path(result["dataset_path"]).exists()


def test_build_dataset_filters_small_runs():
    trace = _sample_trace()
    trace["steps"] = trace["steps"][:1]  # only 1 step
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.lora_pipeline.export_traces", return_value=[trace]), \
             patch("backend.lora_pipeline.DATASET_DIR", Path(tmpdir)):
            result = build_training_dataset(days=7, min_steps=3)
            assert result["total_examples"] == 0


# --- Dataset info ---


def test_dataset_info_empty():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.lora_pipeline.DATASET_DIR", Path(tmpdir)):
            info = get_dataset_info()
            assert info["datasets"] == []
            assert info["total_examples"] == 0


def test_dataset_info_with_files():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmppath = Path(tmpdir)
        ds = tmppath / "training_20260307_120000.jsonl"
        ds.write_text('{"messages": []}\n{"messages": []}\n')
        with patch("backend.lora_pipeline.DATASET_DIR", tmppath):
            info = get_dataset_info()
            assert len(info["datasets"]) == 1
            assert info["datasets"][0]["examples"] == 2


# --- Validation ---


def test_validate_missing_file():
    result = validate_dataset("/nonexistent/file.jsonl")
    assert result["valid"] is False


def test_validate_valid_dataset():
    with tempfile.TemporaryDirectory() as tmpdir:
        fpath = Path(tmpdir) / "valid.jsonl"
        with open(fpath, "w") as f:
            for i in range(15):
                record = {"messages": [
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": f"q{i}"},
                    {"role": "assistant", "content": f"a{i}"},
                ]}
                f.write(json.dumps(record) + "\n")
        result = validate_dataset(str(fpath))
        assert result["valid"] is True
        assert result["total_examples"] == 15


def test_validate_too_small():
    with tempfile.TemporaryDirectory() as tmpdir:
        fpath = Path(tmpdir) / "small.jsonl"
        record = {"messages": [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
        ]}
        with open(fpath, "w") as f:
            f.write(json.dumps(record) + "\n")
        result = validate_dataset(str(fpath))
        assert result["valid"] is False
        assert any("too small" in e.lower() for e in result["errors"])


# --- API endpoints ---


def test_training_datasets_endpoint():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.get("/training/datasets")
    assert r.status_code == 200
    assert "datasets" in r.json()
