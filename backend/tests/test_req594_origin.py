"""REQ-594 clause 6 (phase 2, step 2): only TestRobin's own CloudFront distribution reaches the app.

backend/origin_guard.py is driven as an ASGI app with scopes as uvicorn builds them (server = the listening
socket, client = the connection's own address), in front of a stand-in for the rest of the app. The deploy
part runs deploy/aws/deploy-fargate.sh against REQ-597's stand-in aws.
"""
import asyncio
import json
import logging
from pathlib import Path

import pytest

from backend import origin_guard
from backend.tests.test_req597_deploy_keys import AGENTS, BASE, DEPLOY, calls, fake, run, task_secrets  # noqa: F401

SECRET = "0123456789abcdef" * 4          # made up, 64 lowercase hex characters like the real one
INTERNAL = "172.31.0.0/16"
INSIDE, OUTSIDE = "172.31.7.9", "203.0.113.9"
PLAIN, TLS = 8080, 8443


def scope(path="/runs", method="GET", header=SECRET, client=OUTSIDE, port=PLAIN, kind="http", extra=()):
    headers = [(b"host", b"app.testrobin.ai")] + ([(b"X-TestRobin-Origin".lower(), header.encode())] if header else [])
    return {"type": kind, "path": path, "method": method, "headers": headers + list(extra), "query_string": b"",
            "client": (client, 40000), "server": ("172.31.1.2", port), "scheme": "http", "root_path": "",
            "http_version": "1.1", "asgi": {"version": "3.0"}}


def guarded(**kw):
    """The guard around a stand-in app that records what reached it."""
    reached = []

    async def inner(sc, receive, send):
        reached.append(sc["type"])
        if sc["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"app"})

    kw.setdefault("secret", SECRET)
    kw.setdefault("internal_cidrs", INTERNAL)
    kw.setdefault("production", True)
    kw.setdefault("health_port", PLAIN)
    return origin_guard.mount(inner, **kw), reached


def call(app, sc):
    sent = []

    async def receive():
        return {"type": "websocket.connect"} if sc["type"] == "websocket" else {"type": "http.request", "body": b""}

    async def send(message):
        sent.append(message)

    asyncio.run(app(sc, receive, send))
    return sent


def status(sent):
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def body(sent):
    return b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode()


# --- the header -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/", "/runs", "/health", "/mcp/abc", "/a2a", "/demo", "/traces", "/x/y?z"])
def test_a_request_through_the_distribution_reaches_the_app_on_every_path(path):
    app, reached = guarded()
    assert status(call(app, scope(path=path))) == 200 and reached == ["http"]


@pytest.mark.parametrize("header", [None, "", "0" * 64, SECRET[:-1], SECRET + "0", SECRET.upper()])
def test_a_request_without_the_right_header_is_refused_with_a_plain_403(header):
    app, reached = guarded()
    sent = call(app, scope(header=header))
    assert status(sent) == 403 and body(sent) == origin_guard.DENY_TEXT and reached == []


def test_the_header_twice_is_refused_even_when_both_are_right():
    app, reached = guarded()
    sent = call(app, scope(extra=[(b"x-testrobin-origin", SECRET.encode())]))
    assert status(sent) == 403 and reached == []


def test_a_websocket_without_the_header_is_refused_before_it_is_accepted():
    app, reached = guarded()
    assert call(app, scope(path="/ws", kind="websocket", header=None)) == [
        {"type": "websocket.close", "code": origin_guard.POLICY_VIOLATION}]
    assert reached == []
    call(app, scope(path="/ws", kind="websocket"))
    assert reached == ["websocket"]


def test_the_tls_listener_needs_the_header_too():
    app, reached = guarded()
    assert status(call(app, scope(port=TLS, header=None))) == 403
    assert status(call(app, scope(port=TLS))) == 200 and reached == ["http"]


# --- the load balancer's health checks ------------------------------------------------------------------------

@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("client", [INSIDE, "::ffff:" + INSIDE])
def test_the_load_balancers_health_check_from_inside_the_vpc_passes_without_the_header(method, client):
    app, reached = guarded()
    assert status(call(app, scope(path="/health", method=method, header=None, client=client))) == 200
    assert reached == ["http"]


@pytest.mark.parametrize("change", [
    {"client": OUTSIDE}, {"client": "10.0.0.5"}, {"port": TLS}, {"method": "POST"}, {"path": "/health/"},
    {"path": "/healthz"}, {"path": "/runs"}, {"kind": "websocket"}])
def test_the_exemption_is_exactly_get_or_head_health_on_the_plain_listener_from_the_vpc(change):
    app, reached = guarded()
    kw = dict(path="/health", header=None, client=INSIDE)
    kw.update(change)
    sent = call(app, scope(**kw))
    assert reached == [] and (sent[0]["type"] == "websocket.close" or status(sent) == 403)


def test_a_malformed_vpc_range_stops_the_app_at_start():
    with pytest.raises(ValueError):
        guarded(internal_cidrs="172.31.0.0/16,not-a-range")


def test_without_vpc_ranges_in_production_health_checks_are_refused_and_the_log_says_so(caplog):
    with caplog.at_level(logging.ERROR, logger="testrobin"):
        app, reached = guarded(internal_cidrs="")
    assert status(call(app, scope(path="/health", header=None, client=INSIDE))) == 403
    assert "TESTROBIN_INTERNAL_CIDRS is not set" in caplog.text


# --- failing closed, and off only for development -----------------------------------------------------------

@pytest.mark.parametrize("secret, production", [("", True), ("short", True), ("short", False), (SECRET.upper(), False)])
def test_a_missing_or_malformed_secret_refuses_everything_but_the_health_check(secret, production, caplog):
    with caplog.at_level(logging.ERROR, logger="testrobin"):
        app, reached = guarded(secret=secret, production=production)
    assert "Origin check CLOSED" in caplog.text
    for sent_header in (None, secret, SECRET):
        assert status(call(app, scope(header=sent_header or None))) == 403
    assert status(call(app, scope(path="/health", header=None, client=INSIDE))) == 200


@pytest.mark.parametrize("stored", [SECRET + "\n", "\n" + SECRET + "\n", " " + SECRET + "\t"])
def test_the_secret_as_ssm_stores_it_with_its_newline_is_the_secret(stored, monkeypatch):
    # setup-edge.sh stores `openssl rand -hex 32` with its newline; CloudFront's header carries it stripped
    monkeypatch.setenv(origin_guard.SECRET_ENV, stored)
    app, reached = guarded(secret=None)
    assert status(call(app, scope())) == 200 and reached == ["http"]
    assert status(call(app, scope(header=None))) == 403


def test_a_secret_of_whitespace_only_counts_as_none(caplog):
    blank = " \n"
    with caplog.at_level(logging.ERROR, logger="testrobin"):
        app, reached = guarded(secret=blank)
    assert "Origin check CLOSED: EDGE_ORIGIN_SECRET is not set" in caplog.text
    assert status(call(app, scope())) == 403 and reached == []


def test_outside_production_without_a_secret_the_check_is_off_and_says_so(caplog):
    with caplog.at_level(logging.WARNING, logger="testrobin"):
        app, reached = guarded(secret="", production=False)
    assert "Origin check off" in caplog.text
    assert status(call(app, scope(header=None))) == 200
    assert call(app, scope(path="/ws", kind="websocket", header=None)) == [] and reached == ["http", "websocket"]


def test_the_environment_configures_it(monkeypatch):
    monkeypatch.setenv("EDGE_ORIGIN_SECRET", SECRET)
    monkeypatch.setenv("TESTROBIN_INTERNAL_CIDRS", INTERNAL)
    monkeypatch.setenv("TESTROBIN_ENV", "production")
    monkeypatch.setenv("PORT", str(PLAIN))
    app, reached = guarded(secret=None, internal_cidrs=None, production=None, health_port=None)
    assert status(call(app, scope(header=None))) == 403
    assert status(call(app, scope())) == 200
    assert status(call(app, scope(path="/health", header=None, client=INSIDE))) == 200


def test_lifespan_events_pass_untouched():
    app, reached = guarded()
    call(app, {"type": "lifespan", "asgi": {"version": "3.0"}})
    assert reached == ["lifespan"]


def test_the_secret_is_never_logged_or_answered(caplog):
    with caplog.at_level(logging.DEBUG):
        for secret in (SECRET, "short-but-secret-value", ""):
            app, _ = guarded(secret=secret)
            for header in (None, SECRET, "wrong"):
                sent = call(app, scope(header=header))
                assert SECRET not in body(sent) and "short-but-secret-value" not in body(sent)
    assert SECRET not in caplog.text and "short-but-secret-value" not in caplog.text


def test_the_guard_is_the_outermost_wrapper_of_the_app():
    lines = [line.strip() for line in (Path(origin_guard.__file__).parent / "asgi.py").read_text().splitlines()]
    wraps = [line for line in lines if line.startswith("app = ")]
    assert wraps[-1] == "app = origin_guard.mount(app)"


# --- the deploy gives the app the secret and the VPC's ranges ------------------------------------------------

def taskdef(fake):
    return json.loads((fake / "taskdef.json").read_text())["containerDefinitions"][0]


def test_the_deploy_gives_the_app_the_origin_secret_and_the_vpcs_ranges(fake):
    r = run(fake, DEPLOY, ssm=BASE + AGENTS, FAKE_CIDRS="172.31.0.0/16\t10.20.0.0/16")
    assert r.returncode == 0, r.stderr
    assert "EDGE_ORIGIN_SECRET" in task_secrets(fake)
    env = {e["name"]: e["value"] for e in taskdef(fake)["environment"]}
    assert env["TESTROBIN_INTERNAL_CIDRS"] == "172.31.0.0/16,10.20.0.0/16" and env["TESTROBIN_ENV"] == "production"
    assert all(SECRET not in json.dumps(c) for c in calls(fake))  # the deploy never reads the secret's value


def test_a_deploy_without_the_origin_secret_in_ssm_stops_before_anything_changes(fake):
    r = run(fake, DEPLOY, ssm=[n for n in BASE if n != "EDGE_ORIGIN_SECRET"])
    assert r.returncode != 0 and "SSM /testrobin/EDGE_ORIGIN_SECRET" in r.stderr
    assert not (fake / "taskdef.json").exists()


@pytest.mark.parametrize("answer", ["", "None", "vpc-1", "172.31.0.0", "172.31.0.0/16 junk"])
def test_an_unreadable_vpc_range_stops_the_deploy_before_registering(fake, answer):
    r = run(fake, DEPLOY, ssm=BASE, FAKE_CIDRS=answer)
    assert r.returncode != 0 and "could not read the VPC's address ranges" in r.stderr
    assert not (fake / "taskdef.json").exists()
