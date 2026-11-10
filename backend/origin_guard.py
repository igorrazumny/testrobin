"""REQ-594 clause 6 (phase 2, step 2): only TestRobin's own CloudFront distribution reaches the app.

TestRobin's distribution adds the header X-TestRobin-Origin with a secret to every request it sends to
the app (deploy/aws/setup-edge.py, HEADER). The secret lives in SSM as /testrobin/EDGE_ORIGIN_SECRET
and reaches the task as the environment variable EDGE_ORIGIN_SECRET (REQ-597 clause 2, clarified
2026-11-10). This wrapper, outermost in backend.asgi, lets a request through only when it carries that
header exactly once with that secret, on every path, HTTP and WebSocket alike. Anything else gets a
plain 403, and a WebSocket is refused before it is accepted, so a direct request, or one sent through
another CloudFront distribution, never reaches the app. Until phase 2 removes the load balancer, the
load balancer checks the same header in front of this; afterwards this check is the one that holds.

One exemption, for the load balancer while it exists: GET or HEAD /health on the plain listener (PORT,
8080) from an address inside TESTROBIN_INTERNAL_CIDRS, the VPC's own range. Its health checks carry
no header. The address is the connection's own (backend.serve keeps uvicorn's proxy headers trusted
from 127.0.0.1 only), so nothing outside the VPC can use the exemption, and it never applies on the TLS
listener or to any other path or method.

It fails closed. With a secret that is set but malformed, or in production (TESTROBIN_ENV=production)
with none, every request is refused except that exemption, and the log says why. Outside production with
no secret at all (local development, tests) the check is off, and the log says that too. The secret is
never logged and never part of an answer.
"""
import hmac
import ipaddress
import logging
import os

from starlette.responses import PlainTextResponse

logger = logging.getLogger("testrobin")

HEADER = b"x-testrobin-origin"   # CloudFront's custom origin header (deploy/aws/setup-edge.py)
SECRET_ENV = "EDGE_ORIGIN_SECRET"  # the environment variable the task definition fills from SSM
DENY_TEXT = "TestRobin answers only through app.testrobin.ai."
HEALTH_PATH = "/health"
POLICY_VIOLATION = 1008          # closing a WebSocket before accepting it refuses the handshake with 403


def valid_secret(value):
    """At least 32 lowercase hex characters, as setup-edge.sh creates it and setup-edge.py requires it."""
    return len(value) >= 32 and all(c in "0123456789abcdef" for c in value)


def networks(text):
    """The comma-separated CIDRs of TESTROBIN_INTERNAL_CIDRS. A malformed entry raises ValueError, so a
    wrong setting stops the app at start instead of silently exempting nothing or too much."""
    return [ipaddress.ip_network(part.strip(), strict=False) for part in text.split(",") if part.strip()]


def _address(client):
    """The connection's address as an ip_address (an IPv4-mapped IPv6 address as IPv4), or None."""
    try:
        addr = ipaddress.ip_address(client[0])
    except (TypeError, ValueError, IndexError):
        return None
    return addr.ipv4_mapped or addr if addr.version == 6 else addr


def internal_health_check(scope, internal, health_port):
    """True for GET or HEAD /health on the plain listener from an address inside `internal`."""
    if scope["type"] != "http" or scope.get("method") not in ("GET", "HEAD") or scope.get("path") != HEALTH_PATH:
        return False
    server = scope.get("server") or (None, None)
    if server[1] != health_port:
        return False
    addr = _address(scope.get("client") or ())
    return addr is not None and any(addr in net for net in internal)


def mount(inner, secret=None, internal_cidrs=None, production=None, health_port=None):
    """Wrap `inner`. Each argument defaults to the environment; tests pass their own."""
    if secret is None:
        secret = os.environ.get(SECRET_ENV) or str()
    # Surrounding whitespace is not part of the secret: setup-edge.sh stores `openssl rand -hex 32` with its
    # newline, and setup-edge.py strips it the same way before giving the value to CloudFront and the load
    # balancer (live 2026-11-10: without this the check closed on a valid secret).
    secret = secret.strip()
    internal = networks(os.getenv("TESTROBIN_INTERNAL_CIDRS", "") if internal_cidrs is None else internal_cidrs)
    if production is None:
        production = os.getenv("TESTROBIN_ENV", "").strip().lower() == "production"
    health_port = int(os.getenv("PORT", "8080")) if health_port is None else health_port
    expected = secret.encode() if valid_secret(secret) else None

    if expected is not None:
        mode = "on"
        logger.info("Origin check on: every request needs TestRobin's CloudFront origin header (REQ-594)")
    elif secret or production:
        mode = "closed"
        logger.error("Origin check CLOSED: EDGE_ORIGIN_SECRET is %s, so every request is refused except the "
                     "load balancer's health checks (REQ-594)", "malformed" if secret else "not set")
    else:
        mode = "off"
        logger.warning("Origin check off: no EDGE_ORIGIN_SECRET outside production (REQ-594)")
    if mode != "off" and not internal:
        logger.error("TESTROBIN_INTERNAL_CIDRS is not set: the load balancer's health checks will be refused (REQ-594)")

    async def app(scope, receive, send):
        if mode == "off" or scope["type"] not in ("http", "websocket"):
            await inner(scope, receive, send)
            return
        if internal_health_check(scope, internal, health_port):
            await inner(scope, receive, send)
            return
        if mode == "on":
            values = [value for name, value in scope.get("headers") or [] if name.lower() == HEADER]
            if len(values) == 1 and hmac.compare_digest(values[0], expected):
                await inner(scope, receive, send)
                return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": POLICY_VIOLATION})
            return
        await PlainTextResponse(DENY_TEXT, status_code=403)(scope, receive, send)

    return app
