"""REQ-579: the agent retries TRANSIENT model-API errors (5xx / timeout / connection) instead
of aborting the whole run on the first blip; 4xx / parse errors still fail fast.

These unit-test the classifier `_is_transient_ai_error` (the decision that gates retry-vs-abort)
across the exact exception shapes the `requests` path raises. The retry LOOP itself lives deep
in the run coroutine; the classifier is the load-bearing, testable core of REQ-579.
"""

from backend.agent_orchestrator import _is_transient_ai_error


class _Resp:
    def __init__(self, status_code):
        self.status_code = status_code


class _HTTPError(Exception):
    """Mirrors requests.exceptions.HTTPError: carries a .response with a .status_code."""
    def __init__(self, status_code):
        super().__init__(f"{status_code} Server Error")
        self.response = _Resp(status_code)


class ReadTimeout(Exception):
    pass


class ConnectionError(Exception):  # noqa: A001 - intentionally mirrors requests' name
    pass


class ProtocolError(Exception):
    pass


def test_5xx_is_transient():
    for code in (500, 502, 503, 504):
        assert _is_transient_ai_error(_HTTPError(code)) is True, f"{code} should retry"


def test_4xx_is_not_transient():
    # 429 is handled separately (it IS transient) — see test_429_is_transient.
    for code in (400, 401, 403, 404, 422):
        assert _is_transient_ai_error(_HTTPError(code)) is False, f"{code} should NOT retry"


def test_network_errors_are_transient():
    assert _is_transient_ai_error(ReadTimeout("timed out")) is True
    assert _is_transient_ai_error(ConnectionError("connection aborted")) is True
    assert _is_transient_ai_error(ProtocolError("broken pipe")) is True


def test_parse_and_value_errors_are_not_transient():
    # A JSON/parse error or a programming error must NOT be retried (it would never recover).
    assert _is_transient_ai_error(ValueError("bad json")) is False
    assert _is_transient_ai_error(KeyError("choices")) is False
    assert _is_transient_ai_error(Exception("generic")) is False


def test_429_is_transient():
    # REQ-579: 429 rate-limit IS the canonical transient error — retry it.
    assert _is_transient_ai_error(_HTTPError(429)) is True


def test_constants_present_and_sane():
    from backend import agent_orchestrator as ao
    assert ao.AI_CALL_MAX_RETRIES >= 0
    assert ao.AI_CALL_RETRY_BASE_S >= 0.0


# --- Retry LOOP behaviour (REQ-579, the explicit Testable scenarios) -----------------
import asyncio  # noqa: E402

from backend import agent_orchestrator as ao  # noqa: E402
from backend.agent_orchestrator import _call_ai_with_retries  # noqa: E402


class _FakeRun:
    def __init__(self):
        self.abort_requested = False


def _run(coro):
    return asyncio.run(coro)


def _no_backoff(monkeypatch):
    # zero backoff so the loop runs instantly (delay = base * 2**n = 0)
    monkeypatch.setattr(ao, "AI_CALL_RETRY_BASE_S", 0.0)


def test_loop_500_then_200_continues(monkeypatch):
    """A transient 500 then a 200 → the run CONTINUES (data returned), call made twice."""
    _no_backoff(monkeypatch)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _HTTPError(500)
        return {"ok": True}

    data, exc = _run(_call_ai_with_retries(fn, _FakeRun(), 0))
    assert data == {"ok": True} and exc is None
    assert calls["n"] == 2


def test_loop_429_then_200_continues(monkeypatch):
    _no_backoff(monkeypatch)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _HTTPError(429)
        return {"ok": True}

    data, exc = _run(_call_ai_with_retries(fn, _FakeRun(), 0))
    assert data == {"ok": True} and exc is None
    assert calls["n"] == 2


def test_loop_persistent_5xx_exhausts_and_aborts(monkeypatch):
    """500 on every attempt → (None, exc) after exactly MAX_RETRIES+1 calls."""
    _no_backoff(monkeypatch)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise _HTTPError(503)

    data, exc = _run(_call_ai_with_retries(fn, _FakeRun(), 0))
    assert data is None
    assert isinstance(exc, _HTTPError)
    assert calls["n"] == ao.AI_CALL_MAX_RETRIES + 1


def test_loop_4xx_fails_fast(monkeypatch):
    """A 400 is non-transient → one call, no retry, (None, exc)."""
    _no_backoff(monkeypatch)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise _HTTPError(400)

    data, exc = _run(_call_ai_with_retries(fn, _FakeRun(), 0))
    assert data is None and isinstance(exc, _HTTPError)
    assert calls["n"] == 1


def test_loop_abort_before_first_call(monkeypatch):
    """If the user already aborted, the helper makes NO call and reports abort (None, None)."""
    _no_backoff(monkeypatch)
    run = _FakeRun()
    run.abort_requested = True
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        return {"ok": True}

    data, exc = _run(_call_ai_with_retries(fn, run, 0))
    assert data is None and exc is None
    assert calls["n"] == 0


def test_loop_abort_during_backoff_short_circuits(monkeypatch):
    """A user abort mid-retry stops promptly: 500 raised + abort set → next iteration returns
    (None, None) (treated as user abort, not exhausted-failure)."""
    _no_backoff(monkeypatch)
    run = _FakeRun()
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        run.abort_requested = True   # user stops right after the first transient failure
        raise _HTTPError(500)

    data, exc = _run(_call_ai_with_retries(fn, run, 0))
    assert data is None and exc is None       # abort, not exhausted-error
    assert calls["n"] == 1                     # did not keep retrying after the abort


# --- Backoff loop ACTUALLY exercised (prior tests bypassed it via base=0) ---------

def _mock_sleep(monkeypatch, on_sleep=None):
    """Replace asyncio.sleep with an instant async no-op that records each chunk it was asked
    to sleep, so the chunked-backoff loop runs for real WITHOUT wall-clock delay."""
    chunks = []

    async def fake_sleep(secs):
        chunks.append(secs)
        if on_sleep:
            on_sleep()

    monkeypatch.setattr(ao.asyncio, "sleep", fake_sleep)
    return chunks


def test_backoff_loop_chunks_the_full_delay(monkeypatch):
    """With base=1.0 the first retry waits 1.0s in 0.25s chunks → 4 sleeps that sum to the
    delay (exercises the chunked wait + the drift-free accounting), then the 200 succeeds."""
    monkeypatch.setattr(ao, "AI_CALL_RETRY_BASE_S", 1.0)
    chunks = _mock_sleep(monkeypatch)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _HTTPError(500)
        return {"ok": True}

    data, exc = _run(_call_ai_with_retries(fn, _FakeRun(), 0))
    assert data == {"ok": True} and exc is None
    assert len(chunks) == 4 and abs(sum(chunks) - 1.0) < 1e-9   # 0.25 * 4 == 1.0, no drift


def test_backoff_loop_fractional_base_no_drift(monkeypatch):
    """REQ-579: prove the drift-free accounting for a NON-integer base. base=1.1 →
    delay 1.1 must be slept as 0.25*4 + 0.1 = exactly 1.1 (a naive `waited += 0.25` would
    stop at 1.0 after 4 chunks and never sleep the 0.1 remainder)."""
    monkeypatch.setattr(ao, "AI_CALL_RETRY_BASE_S", 1.1)
    chunks = _mock_sleep(monkeypatch)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] == 1:
            raise _HTTPError(500)
        return {"ok": True}

    data, exc = _run(_call_ai_with_retries(fn, _FakeRun(), 0))
    assert data == {"ok": True} and exc is None
    assert len(chunks) == 5                       # 0.25,0.25,0.25,0.25,0.10
    assert abs(sum(chunks) - 1.1) < 1e-9          # exact total, no drift
    assert abs(chunks[-1] - 0.1) < 1e-9           # fractional remainder slept


def test_backoff_loop_breaks_early_on_abort(monkeypatch):
    """Abort set DURING the backoff wait → the chunked loop stops after the current chunk
    (one sleep, not four) and the run reports an abort."""
    monkeypatch.setattr(ao, "AI_CALL_RETRY_BASE_S", 1.0)
    run = _FakeRun()
    chunks = _mock_sleep(monkeypatch, on_sleep=lambda: setattr(run, "abort_requested", True))
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise _HTTPError(500)

    data, exc = _run(_call_ai_with_retries(fn, run, 0))
    assert data is None and exc is None        # abort
    assert len(chunks) == 1                     # broke after the first chunk, didn't sit out 1.0s
    assert calls["n"] == 1
