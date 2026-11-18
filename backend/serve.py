"""TestRobin's server process (REQ-594 phase 2, step 2): one process, one app, two listeners.

The container runs `python -m backend.serve` (Dockerfile). It checks its TLS material, waits for the
database (backend.db_wait), imports the app (backend.asgi) once, and serves that one app on plain HTTP at
PORT (8080, the load balancer's while it exists) and, when a certificate is configured, on TLS at TLS_PORT
(8443, for CloudFront directly from the cutover on). Both listeners are one process with one event loop and
one app, so runs, browser admission, live streams and evidence are the same whichever listener a request
came in on (clause 9: awake, it is the same product).

The TLS material is ORIGIN_TLS_PAIR: the PEM key followed by the PEM chain, leaf first, in one value, which the
task definition fills from SSM (one value, so a task that starts during a renewal never gets a new key with an
old certificate; the step 2 cert plan, section 3). Unset or empty, there is no TLS
listener, and the log says so. A value that does not load as a key and its certificate stops the process with a
clear message instead of serving without the TLS it was given; so does either of the two variables this one
replaced (ORIGIN_TLS_CERT, ORIGIN_TLS_KEY), which would otherwise be ignored in silence. The pair is written to a
private folder (700, the file 600) for the TLS library and is never logged.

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

PAIR_ENV = "ORIGIN_TLS_PAIR"
REPLACED_ENV = ("ORIGIN_TLS_CERT", "ORIGIN_TLS_KEY")   # read until 2026-11; never set in production
KEEP_ALIVE = 75   # seconds; above the load balancer's 60 s idle timeout and CloudFront's 5 s origin keep-alive
GRACEFUL = 10     # seconds a stopping server waits for open connections (a run page's stream) before closing them


class Listener(uvicorn.Server):
    """A uvicorn server that leaves the signals to this module."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def tls_files(env=None, folder=None):
    """The file holding the environment's TLS pair (key, then chain), or None when it is not set."""
    env = os.environ if env is None else env
    old = [name for name in REPLACED_ENV if env.get(name)]
    if old:
        raise SystemExit(f"{' and '.join(old)} set, but TestRobin reads {PAIR_ENV} (the key, then the chain, in "
                         f"one value) and would ignore it; TestRobin does not start (REQ-594).")
    pair = env.get(PAIR_ENV) or str()
    if not pair:
        return None
    folder = Path(folder) if folder else Path(tempfile.mkdtemp(prefix="testrobin-tls-"))
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    path = str(folder / "pair.pem")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as out:
            out.write(pair if pair.endswith("\n") else pair + "\n")
        os.chmod(path, 0o600)
        # What this proves: the value parses, and the key belongs to the first certificate in it. It does not prove
        # the rest of the chain, the name or the dates: those are checked when the
        # certificate is issued and when the served one is read (certificate plan, section 9).
        ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(path)
    except (ssl.SSLError, OSError, ValueError) as exc:
        raise SystemExit(f"{PAIR_ENV} does not load as a key followed by its certificate chain "
                         f"({type(exc).__name__}); TestRobin does not start (REQ-594).") from None
    return path


def listeners(app, tls, host="0.0.0.0", port=None, tls_port=None):
    """The servers: plain HTTP on PORT with the app's lifespan, and TLS on TLS_PORT without it."""
    port = int(os.environ.get("PORT") or 8080) if port is None else port
    tls_port = int(os.environ.get("TLS_PORT") or 8443) if tls_port is None else tls_port
    common = {"host": host, "log_level": "info", "proxy_headers": False, "timeout_keep_alive": KEEP_ALIVE,
              "timeout_graceful_shutdown": GRACEFUL}
    servers = [Listener(uvicorn.Config(app, port=port, lifespan="auto", **common))]
    if tls:
        servers.append(Listener(uvicorn.Config(app, port=tls_port, lifespan="off", ssl_certfile=tls, **common)))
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
    keep_runs()
    servers = listeners(app, tls)
    if tls is None:
        logger.info("TLS listener off: %s is not set (REQ-594)", PAIR_ENV)
    try:
        asyncio.run(run(servers))   # back when the servers have finished and every task still running was cancelled
    finally:                        # also when a listener raised: the runs' tasks were cancelled and handed over all the same
        try:
            save_evidence_before_exit()
        except Exception:  # noqa: BLE001 - whatever ended the servers is what the process ends with
            logger.exception("REQ-481 the wait for the evidence at shutdown failed")


def keep_runs():
    """REQ-481 clause 6: start this process's heartbeat and sweep (backend/run_sweep.py), in database mode. A run
    the keeper finds taken from this process is told to stop."""
    from backend.db import use_db
    if not use_db():
        return None
    from backend import run_sweep
    from backend.orchestrator import active_runs

    def taken(run_id):   # run_sweep rule 7: stopped, and nothing more of it is stored from here
        from backend import evidence_persist
        evidence_persist.shared().abandon(run_id)
        run = active_runs.get(run_id)
        if run is not None:
            run.abort_requested = True
    keeper = run_sweep.shared(taken=taken)
    keeper.start()
    return keeper


def save_evidence_before_exit(worker=None):
    """REQ-481: the last thing the process does. The runs' tasks have ended (each handed over its final record on
    the way out), so the evidence worker now gets its 20 seconds. What it says is logged as it is: a number of runs
    that were not saved in time, or that it could not be told, which is unknown and never "all saved"."""
    from backend import evidence_persist
    left = (worker or evidence_persist.shared()).drain()
    if left is None:
        logger.error("REQ-481 at shutdown it could not be told whether every run's evidence was saved")
    elif left:
        logger.error("REQ-481 at shutdown %d run(s) still had evidence to save; they read incomplete", left)
    else:
        logger.info("REQ-481 at shutdown every save that was handed over had finished")
    return left


if __name__ == "__main__":
    main()
