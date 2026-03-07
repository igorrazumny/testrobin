"""TestRobin Document Parser — ingests test case files into normalized steps."""

import csv
import io
import json
import logging
import re

import pdfplumber
from docx import Document as DocxDocument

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

    if ext in ("pdf", "docx"):
        raise ValueError(f".{ext} files must be parsed via parse_test_case_bytes()")

    if ext == "json":
        return _parse_json(content, filename)
    elif ext == "csv":
        return _parse_csv(content, filename)
    else:
        return _parse_text(content, filename)


def parse_test_case_bytes(raw: bytes, filename: str) -> dict:
    """Parse a binary test case file (PDF/DOCX) into normalized steps."""
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if ext == "pdf":
        return _parse_pdf(raw, filename)
    elif ext == "docx":
        return _parse_docx(raw, filename)
    else:
        # Fall back to text parsing
        return parse_test_case(raw.decode("utf-8"), filename)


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


def _parse_pdf(raw: bytes, filename: str) -> dict:
    """Parse PDF test case — extract text, then parse as structured text."""
    pages_text = []
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        for page in pdf.pages:
            # Try table extraction first
            tables = page.extract_tables()
            if tables:
                for table in tables:
                    for row in table:
                        if row:
                            pages_text.append("\t".join(c or "" for c in row))
            else:
                text = page.extract_text()
                if text:
                    pages_text.append(text)

    if not pages_text:
        return {"title": filename, "source_file": filename, "steps": []}

    combined = "\n".join(pages_text)

    # Check if it looks tabular (tab-separated rows from table extraction)
    if "\t" in combined:
        return _parse_tabular_text(combined, filename)

    return _parse_text(combined, filename)


def _parse_docx(raw: bytes, filename: str) -> dict:
    """Parse DOCX test case — extract from tables or paragraphs."""
    doc = DocxDocument(io.BytesIO(raw))

    # Try tables first (structured test cases often use tables)
    if doc.tables:
        steps = _extract_steps_from_tables(doc.tables)
        if steps:
            return {"title": filename, "source_file": filename, "steps": steps}

    # Fall back to paragraph text
    lines = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if text:
            lines.append(text)

    if not lines:
        return {"title": filename, "source_file": filename, "steps": []}

    return _parse_text("\n".join(lines), filename)


def _extract_steps_from_tables(tables) -> list[dict]:
    """Extract steps from DOCX tables with flexible header matching."""
    for table in tables:
        if len(table.rows) < 2:
            continue

        # Read header row
        headers = [cell.text.strip().lower().replace(" ", "_") for cell in table.rows[0].cells]

        # Find column indices
        desc_idx = _find_col(headers, ("description", "step_description", "action", "step"))
        if desc_idx is None:
            continue

        exp_idx = _find_col(headers, ("expected_result", "expected", "result"))
        data_idx = _find_col(headers, ("test_data", "data", "value"))
        num_idx = _find_col(headers, ("#", "step_number", "no", "num"))

        steps = []
        for i, row in enumerate(table.rows[1:], 1):
            cells = [cell.text.strip() for cell in row.cells]
            description = cells[desc_idx] if desc_idx < len(cells) else ""
            if not description:
                continue

            step_num = i
            if num_idx is not None and num_idx < len(cells):
                try:
                    step_num = int(cells[num_idx])
                except (ValueError, TypeError):
                    pass

            expected = ""
            if exp_idx is not None and exp_idx < len(cells):
                expected = cells[exp_idx]

            test_data = None
            if data_idx is not None and data_idx < len(cells):
                raw_data = cells[data_idx]
                if raw_data:
                    try:
                        test_data = json.loads(raw_data)
                    except (json.JSONDecodeError, ValueError):
                        test_data = raw_data

            steps.append({
                "step_number": step_num,
                "description": description,
                "expected_result": expected,
                "test_data": test_data,
            })

        if steps:
            return steps

    return []


def _find_col(headers: list[str], candidates: tuple[str, ...]) -> int | None:
    """Find index of first matching column header."""
    for candidate in candidates:
        for i, h in enumerate(headers):
            if candidate in h:
                return i
    return None


def _parse_tabular_text(text: str, filename: str) -> dict:
    """Parse tab-separated text extracted from PDF tables."""
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    if not lines:
        return {"title": filename, "source_file": filename, "steps": []}

    # First line is likely header
    headers = [h.strip().lower().replace(" ", "_") for h in lines[0].split("\t")]

    desc_idx = _find_col(headers, ("description", "step_description", "action", "step"))
    exp_idx = _find_col(headers, ("expected_result", "expected", "result"))
    data_idx = _find_col(headers, ("test_data", "data", "value"))
    num_idx = _find_col(headers, ("#", "step_number", "no", "num"))

    # If no description column found, fall back to text parsing
    if desc_idx is None:
        return _parse_text(text.replace("\t", " "), filename)

    steps = []
    for i, line in enumerate(lines[1:], 1):
        cols = [c.strip() for c in line.split("\t")]
        description = cols[desc_idx] if desc_idx < len(cols) else ""
        if not description:
            continue

        step_num = i
        if num_idx is not None and num_idx < len(cols):
            try:
                step_num = int(cols[num_idx])
            except (ValueError, TypeError):
                pass

        expected = ""
        if exp_idx is not None and exp_idx < len(cols):
            expected = cols[exp_idx]

        test_data = None
        if data_idx is not None and data_idx < len(cols):
            raw_data = cols[data_idx]
            if raw_data:
                try:
                    test_data = json.loads(raw_data)
                except (json.JSONDecodeError, ValueError):
                    test_data = raw_data

        steps.append({
            "step_number": step_num,
            "description": description,
            "expected_result": expected,
            "test_data": test_data,
        })

    return {"title": filename, "source_file": filename, "steps": steps}
