"""REQ-594 clause 5 (phase 2, step 3a): what counts as use, and when the app was last used.

The lifecycle controller puts the app to sleep after two hours without use
(the step 3 design, section 5). This module keeps the time of the last
activity. Activity is a person's request, and work: every start and end of work records it, where
work actually starts and ends (backend.execution_slots: the admission slot taken and released, a run
task spawned and finished; backend.headless_driver: TestRobin's browser reserved and freed). So the two
hours start no earlier than the moment the last work really ended, even for a run that began and
finished between two of the controller's questions, or while the controller could not ask.
When the controller asks while work is running, that moment counts as
well. The process's own start counts too, because someone woke the app.

A request counts as a person's use only when it carries a valid TestRobin login: a Bearer token whose
signature and expiry check out (REQ-594 clause 5 as clarified 2026-11-10).
The app sees requests, not people, and without a login a scanner, a crawler or a link preview reaching it
once every two hours would keep it awake for good; a failed sign-in and the login page itself are not use
either. A wake counts all the same: the process's start sets the time, so the two hours after a wake need
no login. Even with a login, a request is not use when it is one of these:
- not HTTP (WebSocket: the extension's channel and live views; the runs behind them are work);
- /health; the controller's /_control/ paths; the waking page's /_wake paths;
- a background poll: the dashboard marks its automatic refreshes with X-TestRobin-Background: 1,
  so the same endpoint counts when a person opens it and not when an open page refreshes it.
  A client that marks everything as background only makes the app sleep sooner;
- the agents' ways in (/mcp/, /a2a, /.well-known/): agents do not keep the app awake
  (the 2026-11-10 amendment), and the runs they start are work;
- a live run stream (…/stream), which exists only while a run is work.

The wrapper sits inside the origin check (backend.asgi), so only requests that came through
TestRobin's distribution count. Nothing is inferred from the User-Agent.
"""
import time

BACKGROUND = b"x-testrobin-background"
AUTHORIZATION = b"authorization"
_now = time.time       # the clock; tests replace it
_last = _now()


def touch(now=None):
    """Record activity at `now` (default: the current time); the time never goes backwards."""
    global _last
    _last = max(_last, _now() if now is None else now)


def last_activity():
    return _last


def idle_seconds(now=None):
    return max(0.0, (_now() if now is None else now) - _last)


def has_login(scope):
    """True when the request's first Authorization header is a valid TestRobin login: a Bearer token whose
    signature and expiry check out (backend.auth_local.decode_access_token, which needs no database)."""
    values = [v for name, v in scope.get("headers") or [] if name.lower() == AUTHORIZATION]
    text = values[0].decode("latin-1") if values else ""
    if not text.startswith("Bearer "):
        return False
    from backend.auth_local import decode_access_token
    try:
        decode_access_token(text[len("Bearer "):])
    except Exception:  # noqa: BLE001 - an invalid, expired or malformed login is no login
        return False
    return True


def counts_as_use(scope):
    """True when the request is a person's use of the app (see the module's docstring)."""
    if scope.get("type") != "http":
        return False
    path = scope.get("path") or ""
    if path == "/health" or path.startswith(("/_control/", "/_wake", "/mcp/", "/.well-known/")):
        return False
    if path == "/a2a" or path.startswith("/a2a/") or path.endswith("/stream"):
        return False
    if any(name.lower() == BACKGROUND and value == b"1" for name, value in scope.get("headers") or []):
        return False
    return has_login(scope)


def mount(inner):
    """Record a person's request as activity when it arrives, then pass it on unchanged."""
    async def app(scope, receive, send):
        if counts_as_use(scope):
            touch()
        await inner(scope, receive, send)

    return app
