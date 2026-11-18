"""REQ-594 phase 2 step 2: one process serves the app on both listeners (backend/serve.py), after waiting for a
resuming database (backend/db_wait.py).

The listener test runs the real uvicorn servers on local ports, one of them on TLS with a certificate made for
the test, and stops them with a real SIGTERM. The database wait runs against stand-ins for the connection and
the clock, and once against a closed local port through the real driver.
"""
import asyncio
import http.client
import logging
import shutil
import socket
import ssl
import stat
import subprocess
import time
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
def pems(tmp_path_factory):
    """A test authority, a leaf for app.testrobin.ai signed by it, and the leaf's key: (key, leaf, authority).
    Signed with SHA-256 by name: LibreSSL's default is SHA-1, which Python 3.13 refuses."""
    if not shutil.which("openssl"):
        pytest.skip("openssl is needed to make a test certificate")
    d = tmp_path_factory.mktemp("pem")
    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]

    def openssl(*args):
        subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=d)

    openssl("req", "-x509", "-sha256", *ec, "-keyout", "ca-k.pem", "-out", "ca.pem", "-days", "1", "-subj", "/CN=test authority")
    openssl("req", "-sha256", *ec, "-keyout", "k.pem", "-out", "leaf.csr", "-subj", "/CN=app.testrobin.ai")
    openssl("x509", "-req", "-sha256", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca-k.pem", "-CAcreateserial",
            "-out", "leaf.pem", "-days", "1")
    return (d / "k.pem").read_text(), (d / "leaf.pem").read_text(), (d / "ca.pem").read_text()


@pytest.fixture(scope="module")
def pem_pair(pems):
    """The value the task gets: the key, then the chain with the leaf first."""
    return "".join(pems)


# --- TLS material ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("env", [{}, {serve.PAIR_ENV: ""}])
def test_without_tls_material_there_is_no_tls_listener(env):
    assert serve.tls_files(env=env) is None
    assert len(serve.listeners(object(), None, port=1)) == 1


@pytest.mark.parametrize("old", [("ORIGIN_TLS_CERT",), ("ORIGIN_TLS_KEY",), ("ORIGIN_TLS_CERT", "ORIGIN_TLS_KEY")])
def test_a_replaced_variable_stops_the_process_instead_of_being_ignored(old, pem_pair, tmp_path):
    for env in ({name: "x" for name in old}, {**{name: "x" for name in old}, serve.PAIR_ENV: pem_pair}):
        with pytest.raises(SystemExit) as stopped:
            serve.tls_files(env=env, folder=tmp_path / "tls")
        assert all(name in str(stopped.value) for name in old) and serve.PAIR_ENV in str(stopped.value)
    assert not (tmp_path / "tls").exists()


@pytest.mark.parametrize("ending", ["", "\n"])   # SSM hands a value over with or without a last newline
def test_the_pair_is_written_privately_and_loads(pem_pair, tmp_path, ending):
    path = serve.tls_files(env={serve.PAIR_ENV: pem_pair.rstrip("\n") + ending}, folder=tmp_path / "tls")
    assert Path(path).read_text() == pem_pair and Path(path).name == "pair.pem"
    assert stat.S_IMODE((tmp_path / "tls").stat().st_mode) == 0o700
    assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
    assert [p.name for p in (tmp_path / "tls").iterdir()] == ["pair.pem"]


def test_the_chain_first_and_the_key_last_loads_too(pems, tmp_path):
    key, leaf, authority = pems
    assert serve.tls_files(env={serve.PAIR_ENV: leaf + authority + key}, folder=tmp_path / "tls")


def bad_pairs(pems):
    key, leaf, authority = pems
    other = "-----BEGIN PRIVATE KEY-----\nbm90IGEga2V5\n-----END PRIVATE KEY-----\n"
    return {"a key that is none": other + leaf + authority,
            "another certificate's key": key + authority,          # the authority's certificate, the leaf's key
            "the chain in the wrong order": key + authority + leaf,
            "no key": leaf + authority,
            "no certificate": key,
            "only spaces": "  \n ",
            "a cut value": (key + leaf + authority)[:300],
            "not ASCII": key + leaf.replace("-----END", "\u00e9-----END", 1)}


@pytest.mark.parametrize("which", ["a key that is none", "another certificate's key", "the chain in the wrong order",
                                   "no key", "no certificate", "only spaces", "a cut value", "not ASCII"])
def test_a_pair_that_does_not_load_stops_the_process_without_showing_it(pems, tmp_path, which):
    value = bad_pairs(pems)[which]
    with pytest.raises(SystemExit) as stopped:
        serve.tls_files(env={serve.PAIR_ENV: value}, folder=tmp_path / "tls")
    said = str(stopped.value)
    assert "does not load" in said and "TestRobin does not start" in said
    assert "bm90IGEga2V5" not in said and pems[0].splitlines()[1] not in said and "BEGIN" not in said


def test_both_listeners_trust_no_proxy_headers_and_only_the_first_runs_the_lifespan(pem_pair, tmp_path):
    tls = serve.tls_files(env={serve.PAIR_ENV: pem_pair}, folder=tmp_path / "tls")
    plain, secure = serve.listeners(object(), tls, port=18080, tls_port=18443)
    assert (plain.config.port, plain.config.lifespan, plain.config.ssl_certfile) == (18080, "auto", None)
    assert (secure.config.port, secure.config.lifespan, secure.config.ssl_certfile) == (18443, "off", tls)
    assert secure.config.ssl_keyfile is None   # the key is in the same file
    assert plain.config.proxy_headers is False and secure.config.proxy_headers is False


def test_both_listeners_keep_idle_connections_longer_than_the_proxies(pem_pair, tmp_path):
    """Longer than the load balancer's 60 s idle timeout and CloudFront's 5 s origin
    keep-alive, so a proxy never reuses a connection the app has just closed."""
    tls = serve.tls_files(env={serve.PAIR_ENV: pem_pair}, folder=tmp_path / "tls")
    for server in serve.listeners(object(), tls, port=18080, tls_port=18443):
        assert server.config.timeout_keep_alive == serve.KEEP_ALIVE and serve.KEEP_ALIVE > 60


def test_a_connection_idle_for_six_seconds_is_still_open_for_the_next_request():
    """The real listener: a client reuses its connection after 6 idle seconds, which uvicorn's default of 5 s
    would already have closed (the next request then fails, as a proxy's would)."""
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                await send({"type": message["type"] + ".complete"})
                if message["type"] == "lifespan.shutdown":
                    return
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"ok"})

    port = free_port()
    [server] = serve.listeners(app, None, host="127.0.0.1", port=port)
    seen = []

    def client():
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/first")
        first = conn.getresponse()
        first.read()
        local = conn.sock.getsockname()
        time.sleep(6)
        conn.request("GET", "/second")    # on the same connection: http.client opens no new one while it has one
        second = conn.getresponse()
        second.read()
        seen.append((first.status, second.status, conn.sock.getsockname() == local))
        conn.close()

    async def main():
        task = asyncio.ensure_future(serve.run([server]))
        while not server.started:
            await asyncio.sleep(0.05)
        try:
            await asyncio.to_thread(client)
        finally:
            server.should_exit = True
            await task

    asyncio.run(asyncio.wait_for(main(), 30))
    assert seen == [(200, 200, True)]


# --- one process, both listeners -------------------------------------------------------------------------------

def test_one_process_serves_one_app_on_both_listeners_and_a_sigterm_stops_both(pems, pem_pair, tmp_path):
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

    tls = serve.tls_files(env={serve.PAIR_ENV: pem_pair}, folder=tmp_path / "tls")
    p1, p2 = free_port(), free_port()
    servers = serve.listeners(app, tls, host="127.0.0.1", port=p1, tls_port=p2)
    answers, served = [], []

    async def client():
        while not all(s.started for s in servers):
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(verify=False) as c:
            answers.append((await c.get(f"http://127.0.0.1:{p1}/n")).text)
            answers.append((await c.get(f"https://127.0.0.1:{p2}/n")).text)
        served.append(await asyncio.to_thread(ssl.get_server_certificate, ("127.0.0.1", p2)))
        serve.signal.raise_signal(serve.signal.SIGTERM)

    async def both():
        await asyncio.gather(serve.run(servers), client())

    asyncio.run(asyncio.wait_for(both(), 30))
    assert answers == ["1", "2"]  # one app, one state, whichever listener
    assert served == [pems[1]]    # the TLS listener presents the pair's leaf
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
    def never(timeout):
        raise AssertionError("no check may be tried")
    monkeypatch.setenv("RUNROBIN_USE_DB", "false")
    assert db_wait.wait_for_database(attempt=never) is False
    assert db_wait.wait_for_database(url="sqlite:///data/runrobin.db", attempt=never) is False


def test_a_resuming_database_is_waited_for_until_it_answers(caplog):
    clock, outcomes, limits = Clock(), ["OperationalError", "no answer within 10 s", None], []

    def attempt(timeout):
        limits.append(timeout)
        return outcomes.pop(0)

    with caplog.at_level(logging.INFO, logger="testrobin"):
        assert db_wait.wait_for_database(url=URL, deadline=120, attempt=attempt, sleep=clock.sleep, clock=clock)
    assert clock.sleeps == [1.0, 2.0] and limits == [db_wait.ATTEMPT_TIMEOUT] * 3
    assert "Database not ready (attempt 2, 1 s): no answer within 10 s" in caplog.text
    assert "answered after 3 attempts" in caplog.text


def test_a_database_that_never_answers_stops_the_process_by_the_deadline(caplog):
    clock, limits = Clock(), []

    def attempt(timeout):
        limits.append(timeout)
        clock.now += timeout  # every check uses its whole time limit
        return f"no answer within {timeout:.0f} s"

    with caplog.at_level(logging.WARNING, logger="testrobin"), pytest.raises(SystemExit) as stopped:
        db_wait.wait_for_database(url=URL, deadline=30, attempt=attempt, sleep=clock.sleep, clock=clock)
    assert "did not answer within 30 s" in str(stopped.value) and "TestRobin does not start" in str(stopped.value)
    assert clock.now <= 30 and all(0 < limit <= db_wait.ATTEMPT_TIMEOUT for limit in limits)
    assert PASSWORD not in str(stopped.value) and PASSWORD not in caplog.text


def test_an_answer_that_comes_only_after_the_limit_does_not_count():
    clock = Clock()

    def late(timeout):
        clock.now = 4
        return None

    with pytest.raises(SystemExit, match="answered only after the limit"):
        db_wait.wait_for_database(url=URL, deadline=1, attempt=late, sleep=clock.sleep, clock=clock)


def test_the_last_check_gets_only_the_time_that_remains():
    clock, limits = Clock(), []

    def attempt(timeout):
        limits.append(timeout)
        clock.now += 2.5
        return "OperationalError"

    with pytest.raises(SystemExit):
        db_wait.wait_for_database(url=URL, deadline=12, attempt=attempt, sleep=clock.sleep, clock=clock)
    assert limits[0] == db_wait.ATTEMPT_TIMEOUT and limits[-1] < db_wait.ATTEMPT_TIMEOUT


@pytest.mark.parametrize("value", ["inf", "nan", "-1", "0", "abc", "901", "1e400"])
def test_a_limit_that_is_not_a_usable_number_of_seconds_stops_the_process(monkeypatch, value):
    monkeypatch.setenv("TESTROBIN_DB_WAIT_SECONDS", value)
    with pytest.raises(SystemExit, match="TESTROBIN_DB_WAIT_SECONDS must be"):
        db_wait.wait_for_database(url=URL, attempt=lambda timeout: None)


def test_the_limit_comes_from_the_environment(monkeypatch):
    clock = Clock()
    monkeypatch.setenv("TESTROBIN_DB_WAIT_SECONDS", "4")
    with pytest.raises(SystemExit, match="within 4 s"):
        db_wait.wait_for_database(url=URL, attempt=lambda timeout: "OperationalError", sleep=clock.sleep, clock=clock)
    monkeypatch.delenv("TESTROBIN_DB_WAIT_SECONDS")
    assert db_wait.deadline_seconds() == db_wait.DEFAULT_DEADLINE


@pytest.mark.parametrize("printed", [
    "could not connect with password " + PASSWORD,          # the driver's text, plain
    "x" * 190 + PASSWORD,                                    # past a truncation boundary
    "postgresql://u:" + PASSWORD.replace("-", "%2D") + "@h/db",  # URL-encoded
    "Operational Error",                                     # not a type name
])
def test_nothing_a_check_prints_but_a_type_name_reaches_a_message(monkeypatch, printed):
    monkeypatch.setattr(db_wait, "PROBE", "import sys; print(%r); sys.exit(3)" % printed)
    assert db_wait.probe(URL, 10) == "the check failed"
    monkeypatch.setattr(db_wait, "PROBE", "import sys; print('OperationalError'); sys.exit(3)")
    assert db_wait.probe(URL, 10) == "OperationalError"


def test_the_check_takes_the_url_from_its_environment_never_its_command_line(monkeypatch):
    monkeypatch.setattr(db_wait, "PROBE", "import os, sys; sys.exit(0 if os.environ[%r] == %r and %r not in ' '.join(sys.argv) else 3)"
                        % (db_wait.URL_ENV, URL, PASSWORD))
    assert db_wait.probe(URL, 10) is None


def silent_postgres():
    """A local stand-in that speaks PostgreSQL's handshake, then never answers a query."""
    import struct
    import threading
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    seen = []

    def message(tag, body):
        return tag + struct.pack("!I", len(body) + 4) + body

    def read(conn, n):
        data = b""
        while len(data) < n:
            chunk = conn.recv(n - len(data))
            if not chunk:
                raise EOFError
            data += chunk
        return data

    def serve():
        try:
            conn, _ = listener.accept()
            with conn:
                while True:  # an SSL request first, then the startup message
                    size = struct.unpack("!I", read(conn, 4))[0]
                    read(conn, size - 4)
                    if size == 8:
                        conn.sendall(b"N")
                        continue
                    break
                params = [b"server_version\x0016.13\x00", b"client_encoding\x00UTF8\x00",
                          b"server_encoding\x00UTF8\x00", b"DateStyle\x00ISO, MDY\x00", b"integer_datetimes\x00on\x00"]
                conn.sendall(message(b"R", struct.pack("!I", 0)) + b"".join(message(b"S", p) for p in params)
                             + message(b"Z", b"I"))
                kind = read(conn, 1)
                size = struct.unpack("!I", read(conn, 4))[0]
                seen.append((kind + read(conn, size - 4)).decode(errors="replace"))
                while conn.recv(4096):
                    pass
        except (EOFError, OSError):
            pass

    threading.Thread(target=serve, daemon=True).start()
    return listener, seen


def test_a_database_that_connects_and_then_falls_silent_is_bounded_by_the_deadline():
    listener, seen = silent_postgres()
    url = f"postgresql://testrobin:{PASSWORD}@127.0.0.1:{listener.getsockname()[1]}/testrobin?sslmode=disable"
    started = time.monotonic()
    try:
        with pytest.raises(SystemExit) as stopped:
            db_wait.wait_for_database(url=url, deadline=3)
    finally:
        listener.close()
    took = time.monotonic() - started
    assert seen, "the check reached the query, so it hung after connecting"
    assert took < 3 + 1.5, f"took {took:.1f} s for a 3 s limit"
    assert "no answer within" in str(stopped.value) and PASSWORD not in str(stopped.value)


def test_the_real_driver_on_a_closed_port_fails_by_the_deadline():
    url = f"postgresql://testrobin:{PASSWORD}@127.0.0.1:{free_port()}/testrobin"
    with pytest.raises(SystemExit) as stopped:
        db_wait.wait_for_database(url=url, deadline=2.5)
    assert "OperationalError" in str(stopped.value) and PASSWORD not in str(stopped.value)
