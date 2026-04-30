"""Shared regex detectors and merge utilities for natural-language test steps.

Single source of truth for "is this a click-on-input step?", "is this a type
step?", and the line-level merge that REQ-034 applies. Used by both:
- agent_orchestrator.py (orchestrator-level merge of raw script_text lines)
- compiler.py (compiler-level merge of parsed step descriptions before LLM)

Keeping this neutral (no imports from agent_orchestrator or compiler) avoids
circular imports and keeps the detectors testable in isolation.
"""

import re

# Input-family keywords detected with word boundaries. Matches "field" but
# not "fielding"; matches "input" but not "inputs". Multi-word phrases
# ("text area", "search box") are matched as compound shapes.
INPUT_KEYWORD_RE = re.compile(
    r"\b(?:input|field|textarea|text\s*box|text\s*area|"
    r"search\s*(?:box|bar|field)|chat\s*(?:box|input|field))\b",
    re.IGNORECASE,
)

CLICK_VERB_RE = re.compile(r"\bclick\b", re.IGNORECASE)
TYPE_VERB_RE = re.compile(r"\b(?:type|enter)\b", re.IGNORECASE)


def is_click_on_input(line):
    """True if the line is a 'Click on [an input]' instruction."""
    if not CLICK_VERB_RE.search(line):
        return False
    return bool(INPUT_KEYWORD_RE.search(line))


def is_type_step(line):
    """True if the line is a 'Type ...' or 'Enter ...' instruction.

    Word-boundary on both sides so 'typed' / 'typing' / 'entered' don't match.
    """
    return bool(TYPE_VERB_RE.search(line))


def strip_leading_number(line):
    """Strip a leading 'N. ' or 'N) ' step number from a line."""
    return re.sub(r'^\s*\d+[.)]\s*', '', line).strip()


def merge_click_and_type_text(click_line, type_line):
    """Merge 'Click on [target]' + 'Type X' into 'Type X in [target]'."""
    cur = strip_leading_number(click_line)
    nxt = strip_leading_number(type_line)
    target = re.sub(r'(?i)^click\s+(on\s+)?', '', cur).strip()
    return f"{nxt} in {target}"


def merge_click_type_pairs(lines):
    """REQ-034: merge adjacent click-on-input + type lines into a single line.

    Single-step injection (REQ-031) feeds the agent one step at a time. A
    standalone "click on input" step has no visually verifiable post-condition
    (focus state isn't reliably captured), so the agent loops with slightly
    different coordinates. Merging with the immediately-following type step
    lets the agent execute via type_text(x, y, text) (REQ-033) — atomic
    click+type whose post-condition (typed text appears in input) IS verifiable.

    lines: list of stripped, non-empty script lines.
    Returns: list of lines with merge applied. Pass-through for non-matching pairs.
    """
    merged = []
    i = 0
    while i < len(lines):
        cur = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else None
        if nxt and is_click_on_input(cur) and is_type_step(nxt):
            merged.append(merge_click_and_type_text(cur, nxt))
            i += 2
        else:
            merged.append(cur)
            i += 1
    return merged


def merge_parsed_pairs(parsed_steps):
    """REQ-034 applied at the parsed-step-dict level (used by the compiler).

    Same merge semantics as `merge_click_type_pairs` but operates on the
    parsed step dicts (with `description`, `expected_result`, `test_data`
    fields). Output is renumbered sequentially. Preserves the type step's
    expected_result and test_data (dominant intent of the merged step).

    Defensive: never mutates the caller's dicts — non-merged steps are
    shallow-copied via dict(...) before any field touches them.
    """
    if not parsed_steps:
        return parsed_steps

    out = []
    i = 0
    while i < len(parsed_steps):
        cur = parsed_steps[i]
        nxt = parsed_steps[i + 1] if i + 1 < len(parsed_steps) else None
        cur_desc = (cur.get("description") or "").strip()
        nxt_desc = (nxt.get("description") or "").strip() if nxt else ""
        if nxt and is_click_on_input(cur_desc) and is_type_step(nxt_desc):
            target = re.sub(r'(?i)^click\s+(on\s+)?', '', cur_desc).strip()
            out.append({
                "step_number": cur.get("step_number", i + 1),
                "description": f"{nxt_desc} in {target}",
                "expected_result": (
                    nxt.get("expected_result") or cur.get("expected_result") or ""
                ),
                "test_data": nxt.get("test_data") or cur.get("test_data"),
            })
            i += 2
        else:
            # Shallow-copy so the renumber pass below does not mutate caller data.
            out.append(dict(cur))
            i += 1

    for idx, step in enumerate(out):
        step["step_number"] = idx + 1
    return out
