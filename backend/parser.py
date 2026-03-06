"""TestRobin Document Parser — ingests test case files into normalized steps."""

import csv
import io
import json
import logging

logger = logging.getLogger("testrobin")


def parse_test_case(content: str, filename: str) -> dict:
    """Parse a test case file into normalized step format.

    Args:
        content: File content as string.
        filename: Original filename (used to detect format).

    Returns:
        dict with keys: title, source_file, steps[]
        Each step: step_number, description, expected_result, test_data
    """
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "txt"

    if ext == "json":
        return _parse_json(content, filename)
    elif ext == "csv":
        return _parse_csv(content, filename)
    else:
        return _parse_text(content, filename)


def _parse_json(content: str, filename: str) -> dict:
    """Parse JSON test case.

    Expected format:
    {
      "title": "Test Case Name",
      "steps": [
        {"description": "...", "expected_result": "...", "test_data": {...}}
      ]
    }
    """
    data = json.loads(content)

    # Handle flat list of steps
    if isinstance(data, list):
        data = {"title": filename, "steps": data}

    steps = []
    for i, step in enumerate(data.get("steps", []), 1):
        steps.append(_normalize_step(i, step))

    return {
        "title": data.get("title", filename),
        "source_file": filename,
        "steps": steps,
    }


def _parse_csv(content: str, filename: str) -> dict:
    """Parse CSV test case.

    Expected columns: step (or #), description, expected_result, test_data
    First row is header.
    """
    reader = csv.DictReader(io.StringIO(content))
    steps = []

    for i, row in enumerate(reader, 1):
        # Normalize column names (case-insensitive, strip whitespace)
        normalized = {k.strip().lower().replace(" ", "_"): v.strip()
                      for k, v in row.items() if k}

        description = (normalized.get("description")
                       or normalized.get("step_description")
                       or normalized.get("action")
                       or normalized.get("step")
                       or "")

        expected = (normalized.get("expected_result")
                    or normalized.get("expected")
                    or normalized.get("result")
                    or "")

        test_data_raw = (normalized.get("test_data")
                         or normalized.get("data")
                         or normalized.get("value")
                         or None)

        test_data = None
        if test_data_raw:
            try:
                test_data = json.loads(test_data_raw)
            except (json.JSONDecodeError, ValueError):
                test_data = test_data_raw

        raw_num = normalized.get("#", normalized.get("step_number", ""))
        try:
            step_num = int(raw_num) if raw_num else i
        except (ValueError, TypeError):
            step_num = i

        steps.append({
            "step_number": step_num,
            "description": description,
            "expected_result": expected,
            "test_data": test_data,
        })

    return {
        "title": filename,
        "source_file": filename,
        "steps": steps,
    }


def _parse_text(content: str, filename: str) -> dict:
    """Parse plain text test case.

    Supports:
    - Numbered lines: "1. Do something"
    - "Step N:" prefix
    - Lines starting with "-" or "*"
    """
    lines = [line.strip() for line in content.strip().splitlines() if line.strip()]
    steps = []
    step_num = 0

    for line in lines:
        # Skip obvious headers/titles
        if line.startswith("#") or line.startswith("="):
            continue

        # Try to extract step number
        description = line
        matched = False

        # "1. description" or "1) description"
        for sep in [". ", ") "]:
            if sep in line:
                prefix, rest = line.split(sep, 1)
                if prefix.strip().isdigit():
                    step_num = int(prefix.strip())
                    description = rest.strip()
                    matched = True
                    break

        # "Step 3: description"
        if not matched and line.lower().startswith("step"):
            parts = line.split(":", 1)
            if len(parts) == 2:
                num_part = parts[0].replace("Step", "").replace("step", "").strip()
                if num_part.isdigit():
                    step_num = int(num_part)
                description = parts[1].strip() if len(parts) > 1 else line
                matched = True

        # "- description" or "* description"
        if not matched and line[0] in "-*":
            step_num += 1
            description = line[1:].strip()
            matched = True

        if not matched:
            step_num += 1

        if description:
            steps.append({
                "step_number": step_num,
                "description": description,
                "expected_result": "",
                "test_data": None,
            })

    return {
        "title": filename,
        "source_file": filename,
        "steps": steps,
    }


def _normalize_step(step_number: int, step: dict) -> dict:
    """Normalize a step dict to standard format."""
    if isinstance(step, str):
        return {
            "step_number": step_number,
            "description": step,
            "expected_result": "",
            "test_data": None,
        }

    return {
        "step_number": step.get("step_number", step_number),
        "description": (step.get("description")
                        or step.get("action")
                        or step.get("step")
                        or ""),
        "expected_result": (step.get("expected_result")
                            or step.get("expected")
                            or ""),
        "test_data": step.get("test_data") or step.get("data"),
    }
