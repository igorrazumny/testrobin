"""REQ-594 phase 2 step 2: one process serves the app on both listeners (backend/serve.py), after waiting for a
resuming database (backend/db_wait.py).

The listener test runs the real uvicorn servers on local ports, one of them on TLS with a certificate made for
the test, and stops them with a real SIGTERM. The database wait runs against stand-ins for the connection and
the clock, and once against a closed local port through the real driver.
"""
import asyncio
import logging
import shutil
import socket
import stat
import subprocess
from pathlib import Path

import httpx
import pytest

from backend import db_wait, serve

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "not-a-real-pw-41"   # made up


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def pem_pair(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("openssl is needed to make a test certificate")
    d = tmp_path_factory.mktemp("pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                    "-keyout", str(d / "k.pem"), "-out", str(d / "c.pem"), "-days", "1", "-subj", "/CN=app.testrobin.ai"],
                   check=True, capture_output=True)
    return (d / "c.pem").read_text(), (d / "k.pem").read_text()


# --- TLS material ---------------------------------------------------------------------------------------------

def test_without_tls_material_there_is_no_tls_listener():
    assert serve.tls_files(env={}) is None
    assert len(serve.listeners(object(), None, port=1)) == 1


@pytest.mark.parametrize("only", [serve.CERT_ENV, serve.KEY_ENV])
def test_half_the_tls_pair_stops_the_process(only):
    with pytest.raises(SystemExit, match="Only one of"):
        serve.tls_files(env={only: "x"})


def test_the_pair_is_written_privately_and_loads(pem_pair, tmp_path):
    cert, key = pem_pair
    paths = serve.tls_files(env={serve.CERT_ENV: cert, serve.KEY_ENV: key}, folder=tmp_path / "tls")
    assert [Path(p).read_text() for p in paths] == [cert, key]
    assert stat.S_IMODE((tmp_path / "tls").stat().st_mode) == 0o700
    assert all(stat.S_IMODE(Path(p).stat().st_mode) == 0o600 for p in paths)


def test_a_pair_that_does_not_load_stops_the_process_without_showing_it(pem_pair, tmp_path):
    cert, _ = pem_pair
    wrong_key = "-----BEGIN PRIVATE KEY-----\nbm90IGEga2V5\n-----END PRIVATE KEY-----\n"
    with pytest.raises(SystemExit) as stopped:
        serve.tls_files(env={serve.CERT_ENV: cert, serve.KEY_ENV: wrong_key}, folder=tmp_path / "tls")
    assert "do not load" in str(stopped.value) and "bm90IGEga2V5" not in str(stopped.value)


def test_both_listeners_trust_no_proxy_headers_and_only_the_first_runs_the_lifespan(pem_pair, tmp_path):
    tls = serve.tls_files(env={serve.CERT_ENV: pem_pair[0], serve.KEY_ENV: pem_pair[1]}, folder=tmp_path / "tls")
    plain, secure = serve.listeners(object(), tls, port=18080, tls_port=18443)
    assert (plain.config.port, plain.config.lifespan, plain.config.ssl_certfile) == (18080, "auto", None)
    assert (secure.config.port, secure.config.lifespan, secure.config.ssl_certfile) == (18443, "off", tls[0])
    assert plain.config.proxy_headers is False and secure.config.proxy_headers is False


# --- one process, both listeners -------------------------------------------------------------------------------

def test_one_process_serves_one_app_on_both_listeners_and_a_sigterm_stops_both(pem_pair, tmp_path):
    state = {"requests": 0, "lifespan": []}

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                state["lifespan"].append(message["type"])
                await send({"type": message["type"] + ".complete"})
                if message["type"] == "lifespan.shutdown":
                    return
        state["requests"] += 1
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": str(state["requests"]).encode()})

    tls = serve.tls_files(env={serve.CERT_ENV: pem_pair[0], serve.KEY_ENV: pem_pair[1]}, folder=tmp_path / "tls")
    p1, p2 = free_port(), free_port()
    servers = serve.listeners(app, tls, host="127.0.0.1", port=p1, tls_port=p2)
    answers = []

    async def client():
        while not all(s.started for s in servers):
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(verify=False) as c:
            answers.append((await c.get(f"http://127.0.0.1:{p1}/n")).text)
            answers.append((await c.get(f"https://127.0.0.1:{p2}/n")).text)
        serve.signal.raise_signal(serve.signal.SIGTERM)

    async def both():
        await asyncio.gather(serve.run(servers), client())

    asyncio.run(asyncio.wait_for(both(), 30))
    assert answers == ["1", "2"]  # one app, one state, whichever listener
    assert state["lifespan"] == ["lifespan.startup", "lifespan.shutdown"]
    assert all(s.should_exit for s in servers)


def test_when_one_server_stops_on_its_own_the_others_are_asked_to_finish():
    class Fake:
        def __init__(self, quits):
            self.quits, self.should_exit, self.force_exit = quits, False, False

        async def serve(self):
            while not (self.quits or self.should_exit):
                await asyncio.sleep(0.01)

    servers = [Fake(quits=False), Fake(quits=True)]
    asyncio.run(asyncio.wait_for(serve.run(servers), 5))
    assert servers[0].should_exit


def test_the_container_starts_backend_serve():
    cmd = [line for line in (ROOT / "Dockerfile").read_text().splitlines() if line.startswith("CMD ")]
    assert cmd == ['CMD ["python", "-u", "-m", "backend.serve"]']


# --- waiting for a resuming database ----------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


URL = f"postgresql://testrobin:{PASSWORD}@db.example:5432/testrobin"


def test_nothing_to_wait_for_without_a_database_or_with_sqlite(monkeypatch):
    def never():
        raise AssertionError("no connection may be tried")
    monkeypatch.setenv("RUNROBIN_USE_DB", "false")
    assert db_wait.wait_for_database(connect=never) is False
    assert db_wait.wait_for_database(url="sqlite:///data/runrobin.db", connect=never) is False


def test_a_resuming_database_is_waited_for_until_it_answers(caplog):
    clock, failures = Clock(), [ConnectionError("starting"), ConnectionError("starting")]

    def connect():
        if failures:
            raise failures.pop()

    with caplog.at_level(logging.INFO, logger="testrobin"):
        assert db_wait.wait_for_database(url=URL, deadline=120, connect=connect, sleep=clock.sleep, clock=clock)
    assert clock.sleeps == [1.0, 2.0]
    assert "Database not ready (attempt 2" in caplog.text and "answered after 3 attempts" in caplog.text


def test_a_database_that_never_answers_stops_the_process_by_the_deadline_without_its_password(caplog):
    clock = Clock()

    def connect():
        raise ConnectionError(f"could not connect with password {PASSWORD}")

    with caplog.at_level(logging.WARNING, logger="testrobin"), pytest.raises(SystemExit) as stopped:
        db_wait.wait_for_database(url=URL, deadline=30, connect=connect, sleep=clock.sleep, clock=clock)
    assert "did not answer within 30 s" in str(stopped.value) and "TestRobin does not start" in str(stopped.value)
    assert clock.now <= 30 and max(clock.sleeps) == db_wait.MAX_PAUSE
    assert PASSWORD not in str(stopped.value) and PASSWORD not in caplog.text and "***" in caplog.text


def test_the_deadline_comes_from_the_environment(monkeypatch):
    clock = Clock()
    monkeypatch.setenv("TESTROBIN_DB_WAIT_SECONDS", "4")
    with pytest.raises(SystemExit, match="within 4 s"):
        db_wait.wait_for_database(url=URL, connect=lambda: 1 / 0, sleep=clock.sleep, clock=clock)


def test_the_real_driver_on_a_closed_port_fails_by_the_deadline():
    url = f"postgresql://testrobin:{PASSWORD}@127.0.0.1:{free_port()}/testrobin"
    with pytest.raises(SystemExit) as stopped:
        db_wait.wait_for_database(url=url, deadline=0.5)
    assert "OperationalError" in str(stopped.value) and PASSWORD not in str(stopped.value)
