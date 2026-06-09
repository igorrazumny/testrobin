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
    for code in (400, 401, 403, 404, 422, 429):
        # 429 (rate limit) is debatable, but per REQ-579 we fail fast on all 4xx — only 5xx/network retry.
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


def test_constants_present_and_sane():
    from backend import agent_orchestrator as ao
    assert ao.AI_CALL_MAX_RETRIES >= 0
    assert ao.AI_CALL_RETRY_BASE_S >= 0.0
