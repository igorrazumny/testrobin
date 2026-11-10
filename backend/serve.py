"""TestRobin's server process (REQ-594 phase 2, step 2): one process, one app, two listeners.

The container runs `python -m backend.serve` (Dockerfile). It checks its TLS material, waits for the
database (backend.db_wait), imports the app (backend.asgi) once, and serves that one app on plain HTTP at
PORT (8080, the load balancer's while it exists) and, when a certificate is configured, on TLS at TLS_PORT
(8443, for CloudFront directly from the cutover on). Both listeners are one process with one event loop and
one app, so runs, browser admission, live streams and evidence are the same whichever listener a request
came in on (clause 9: awake, it is the same product).

The TLS material is ORIGIN_TLS_CERT (the PEM chain) and ORIGIN_TLS_KEY (the PEM key), which the task
definition fills from SSM. With neither there is no TLS listener, and the log says so. With only one, or a
pair that does not load, the process stops with a clear message instead of serving without the TLS it was
given. The pair is written to a private folder (700, files 600) for the TLS library and is never logged.

Signals: each uvicorn server captures SIGTERM and SIGINT itself and restores the previous handler when it
finishes, which with two servers in one loop would stop only one of them. Here the process owns the
signals: SIGTERM or SIGINT asks every server to finish (a second SIGINT forces it, as in uvicorn), and when
one stops on its own the others are asked to finish too. Only the first listener runs the app's lifespan,
so startup and shutdown handlers run once. No proxy headers are trusted: a request's client is the
connection's own address, which REQ-594's origin check relies on. Before this module, uvicorn trusted them
from 127.0.0.1 only, where no request came from, so nothing else changes.

Keep-alive: an idle connection stays open for KEEP_ALIVE seconds, longer than the proxies in front keep one:
the load balancer's idle timeout (60 s, AWS's default, read live 2026-11-10) and CloudFront's origin keep-alive
(5 s, deploy/aws/setup-edge.py). A proxy that reuses an idle connection then never meets one the app has just
closed. uvicorn's default of 5 s allowed that race, which the load balancer answers with a 502 and which,
after the cutover, would show CloudFront's waking page to a person using an awake app.
"""
import asyncio
import contextlib
import logging
import os
import signal
import ssl
import tempfile
import threading
from pathlib import Path

import uvicorn

logger = logging.getLogger("testrobin")

CERT_ENV, KEY_ENV = "ORIGIN_TLS_CERT", "ORIGIN_TLS_KEY"
KEEP_ALIVE = 75   # seconds; above the load balancer's 60 s idle timeout and CloudFront's 5 s origin keep-alive


class Listener(uvicorn.Server):
    """A uvicorn server that leaves the signals to this module."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def tls_files(env=None, folder=None):
    """(certfile, keyfile) written from the environment's TLS pair, or None when neither is set."""
    env = os.environ if env is None else env
    cert, key = env.get(CERT_ENV) or str(), env.get(KEY_ENV) or str()
    if not cert and not key:
        return None
    if not cert or not key:
        raise SystemExit(f"Only one of {CERT_ENV} and {KEY_ENV} is set; give both or neither (REQ-594).")
    folder = Path(folder) if folder else Path(tempfile.mkdtemp(prefix="testrobin-tls-"))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    paths = [str(folder / "cert.pem"), str(folder / "key.pem")]
    try:
        for path, pem in zip(paths, (cert, key)):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as out:
                out.write(pem if pem.endswith("\n") else pem + "\n")
            os.chmod(path, 0o600)
        ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(*paths)
    except (ssl.SSLError, OSError, ValueError) as exc:
        raise SystemExit(f"{CERT_ENV} and {KEY_ENV} do not load as a certificate and its key "
                         f"({type(exc).__name__}); TestRobin does not start (REQ-594).") from None
    return tuple(paths)


def listeners(app, tls, host="0.0.0.0", port=None, tls_port=None):
    """The servers: plain HTTP on PORT with the app's lifespan, and TLS on TLS_PORT without it."""
    port = int(os.environ.get("PORT") or 8080) if port is None else port
    tls_port = int(os.environ.get("TLS_PORT") or 8443) if tls_port is None else tls_port
    common = {"host": host, "log_level": "info", "proxy_headers": False, "timeout_keep_alive": KEEP_ALIVE}
    servers = [Listener(uvicorn.Config(app, port=port, lifespan="auto", **common))]
    if tls:
        servers.append(Listener(uvicorn.Config(app, port=tls_port, lifespan="off", ssl_certfile=tls[0],
                                               ssl_keyfile=tls[1], **common)))
    return servers


async def run(servers):
    """Serve until a signal, or until any server stops; then let every server finish."""
    def stop(sig, frame):
        for server in servers:
            if server.should_exit and sig == signal.SIGINT:
                server.force_exit = True
            server.should_exit = True

    in_main = threading.current_thread() is threading.main_thread()  # signals can only be set there
    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGTERM)} if in_main else {}
    try:
        tasks = [asyncio.ensure_future(server.serve()) for server in servers]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for server in servers:
            server.should_exit = True
        await asyncio.gather(*tasks)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main():
    logging.basicConfig(level=logging.INFO)  # until backend.main sets up the app's own logging on import
    tls = tls_files()
    from backend.db_wait import wait_for_database
    wait_for_database()
    from backend.asgi import app
    servers = listeners(app, tls)
    if tls is None:
        logger.info("TLS listener off: %s and %s are not set (REQ-594)", CERT_ENV, KEY_ENV)
    asyncio.run(run(servers))


if __name__ == "__main__":
    main()
