"""REQ-521 — _confirm_click_position smoke test.

Three sequential Python crashes
(an UnboundLocalError on step_intent, then two TypeErrors
on target_desc[:60] slicing) happened in this exact function. The 41-case
classifier pytest only covered pure helpers; this happy-path smoke
exercises the integration loop enough to reproduce all three crash
classes if they regress.

Test strategy: monkeypatch the side-effect functions (_wait_for_message,
_provider_call_chat) and run one happy-path round to verdict="confirm".
A failure here means we've reintroduced one of the historical bugs.

NOT a full integration test — REQ-519 tracks the proper async/DOM
harness. This is just a regression guard for a bug class that came
back 3 times.
"""

import base64
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend import agent_orchestrator


# 1×1 transparent PNG (smallest valid PNG so _png_dimensions doesn't bail).
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8A"
    "AAAASUVORK5CYII="
)


def _fake_confirm_response(verdict_line="confirm", on_label="Submit button"):
    """Mimic the httpx-style response from _provider_call_chat."""
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "choices": [{"message": {"content": f"on: {on_label}\n{verdict_line}"}}]
    }
    return resp


def _patched_wait_for_message_factory():
    """Returns a stateful async stub for _wait_for_message that emits
    marker_result then screenshot_result in alternation per round."""
    calls = {"n": 0}

    async def stub(kind, sub_step, queue, timeout=None, run=None):
        calls["n"] += 1
        if kind == "marker_result":
            return {"ok": True, "generationId": f"gen-{sub_step}"}
        if kind == "screenshot_result":
            return {"screenshot": _TINY_PNG_B64,
                    "viewport": {"width": 1280, "height": 720}}
        return None

    return stub, calls


@pytest.fixture
def mock_environment(monkeypatch):
    """Patch the integration-layer side effects."""
    stub, calls = _patched_wait_for_message_factory()
    monkeypatch.setattr(agent_orchestrator, "_wait_for_message", stub)
    monkeypatch.setattr(
        agent_orchestrator, "_provider_call_chat",
        lambda *a, **kw: _fake_confirm_response(),
    )
    return calls


@pytest.mark.asyncio
async def test_action_click_happy_path_no_crash(mock_environment):
    """Regression guard: step_intent must be defined before round 0
    reads it (UnboundLocalError). target_desc[:60] sites
    must accept non-string truthy values without TypeError."""
    ws_send = AsyncMock()
    ws_queue = AsyncMock()
    run = MagicMock()
    run.cancel_requested = False

    result = await agent_orchestrator._confirm_click_position(
        ai_x=400, ai_y=300,
        target_desc="Submit button",  # normal string path
        step_text="Click the Submit button",
        image_width=1280, image_height=720,
        viewport_width=1280, viewport_height=720,
        ws_send=ws_send,
        ws_receive_queue=ws_queue,
        run=run,
        iteration=1,
    )
    assert result["confirmed"] is True
    assert result["x"] == 400
    assert result["y"] == 300
    # show_marker fired with roundIdx because step_intent is ACTION_CLICK.
    show_marker_calls = [c.args[0] for c in ws_send.call_args_list
                         if c.args[0].get("type") == "show_marker"]
    assert show_marker_calls
    assert "roundIdx" in show_marker_calls[0]


@pytest.mark.asyncio
async def test_action_click_dict_target_desc_no_crash(mock_environment):
    """Regression: a truthy non-string target_desc (dict
    passed by upstream-drift caller) used to TypeError on [:60] slicing.
    The str() coercion at both telemetry (~1820) and accept-log (~2066)
    sites must absorb it."""
    ws_send = AsyncMock()
    ws_queue = AsyncMock()
    run = MagicMock()
    run.cancel_requested = False

    # Pass a dict — exactly the upstream-drift threat model an earlier
    # commit was written against. Pre-fix this would TypeError out of the
    # telemetry log on round 0; post-fix it must run cleanly to verdict.
    result = await agent_orchestrator._confirm_click_position(
        ai_x=100, ai_y=100,
        target_desc={"label": "Submit", "ref": "btn-1"},
        step_text="Click the Submit button",
        image_width=1280, image_height=720,
        viewport_width=1280, viewport_height=720,
        ws_send=ws_send,
        ws_receive_queue=ws_queue,
        run=run,
        iteration=2,
    )
    assert result["confirmed"] is True


@pytest.mark.asyncio
async def test_matrix_path_no_crash(monkeypatch):
    """OTHER (matrix) path must also survive a happy-path round without
    crashing. The simple-prompt vs strict-prompt branch + the
    _accept_confirm_verdict(OTHER, row_match, col_match) gate are
    exercised together."""
    # Reply with row+column+confirm so the matrix verdict gate passes.
    def confirm_with_row_col(*a, **kw):
        return _fake_matrix_response()

    def _fake_matrix_response():
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "choices": [{"message": {"content":
                "row: DCA\ncolumn: Rarely\nconfirm"}}]
        }
        return resp

    stub, _ = _patched_wait_for_message_factory()
    monkeypatch.setattr(agent_orchestrator, "_wait_for_message", stub)
    monkeypatch.setattr(agent_orchestrator, "_provider_call_chat",
                        confirm_with_row_col)

    ws_send = AsyncMock()
    ws_queue = AsyncMock()
    run = MagicMock()
    run.cancel_requested = False

    result = await agent_orchestrator._confirm_click_position(
        ai_x=500, ai_y=400,
        target_desc="Rarely cell in DCA row",
        step_text="Click the 'Rarely' checkbox in the DCA row of the familiarity matrix",
        image_width=1280, image_height=720,
        viewport_width=1280, viewport_height=720,
        ws_send=ws_send,
        ws_receive_queue=ws_queue,
        run=run,
        iteration=3,
    )
    assert result["confirmed"] is True
    # REQ-518 (2026-05-29): matrix path now
    # INCLUDES roundIdx so it rotates through the 5-variant palette and
    # red-on-red collisions resolve on later rounds. content.js still
    # renders v0 for round 0 to preserve the REQ-518 'round 0 byte-
    # identical to pre-REQ-518' guarantee; the payload always carries
    # roundIdx for telemetry parity.
    show_marker_calls = [c.args[0] for c in ws_send.call_args_list
                         if c.args[0].get("type") == "show_marker"]
    assert show_marker_calls
    assert show_marker_calls[0]["roundIdx"] == 0
