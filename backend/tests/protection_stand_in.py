"""REQ-594 phase 2, step 3c: stand-ins for the tests of backend/task_protection.py.

The ECS agent and the task metadata endpoint are one real local HTTP server: the agent's answers (status, body, delay)
are scripted per request and every request is recorded; the metadata endpoint answers this task's ARN. The manager
runs on an injected monotonic clock; expiries are judged against wall time.
"""
import asyncio
import datetime
import http.server
import json
import socket
import struct
import threading
import time

import pytest

from backend import task_protection as tp

HOUR = 3600
ARN = "arn:aws:ecs:us-east-2:123456789012:task/testrobin/0a1b2c3d4e5f"
ENABLE = {"ProtectionEnabled": True, "ExpiresInMinutes": 60}
CLEAR = {"ProtectionEnabled": False}


class Agent(http.server.ThreadingHTTPServer):
    """The ECS agent's /task-protection/v1/state, answers scripted per request, and the metadata endpoint's /task."""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.script, self.seen, self.arn, self.metadata_reads = [], [], ARN, 0
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.server_port}"

    @property
    def metadata(self):
        return self.base + "/meta"

    def answer(self, *answers):
        self.script.extend(answers)

    def puts(self):
        return [body for method, _, body in self.seen if method == "PUT"]

    def close(self):
        self.shutdown()
        self.server_close()


class _Handler(http.server.BaseHTTPRequestHandler):
    def _reply(self):
        if self.path == "/meta/task":
            self.server.metadata_reads += 1
            status, doc, delay = (200, {"TaskARN": self.server.arn}, 0) if self.server.arn else (500, {}, 0)
        else:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            self.server.seen.append((self.command, self.path, body))
            status, doc, delay = (self.server.script.pop(0) if self.server.script
                                  else (500, {"error": {"Code": "Unscripted"}}, 0))
        if delay:
            time.sleep(delay)
        if doc in LOST:   # the request arrived (and is recorded as done); its reply is lost
            self.close_connection = True
            if doc == "reset":       # an RST instead of an orderly close
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            elif doc == "truncate":  # the headers promise more body than ever comes
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "200")
                self.end_headers()
                self.wfile.write(b'{"protection": {"ProtectionEn')
            return                   # "drop": no reply at all, the connection just closes
        raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass   # the client gave up first

    do_PUT = do_GET = _reply

    def log_message(self, *args):
        pass


@pytest.fixture
def agent():
    server = Agent()
    yield server
    server.close()


def iso(seconds_ahead):
    moment = datetime.datetime.fromtimestamp(time.time() + seconds_ahead, datetime.timezone.utc)
    return moment.isoformat().replace("+00:00", "Z")


def on(seconds_ahead=HOUR, fmt=iso, arn=ARN):
    return 200, {"protection": {"ProtectionEnabled": True, "ExpirationDate": fmt(seconds_ahead), "TaskArn": arn}}, 0

LOST = ("drop", "reset", "truncate")   # replies lost after the request arrived
OFF = (200, {"protection": {"ProtectionEnabled": False, "ExpirationDate": None, "TaskArn": ARN}}, 0)


def slow(answer, delay):
    return answer[0], answer[1], delay


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def manager(agent, timeout=2.0):
    counts = {"admission_held": False, "browser_reserved": False, "run_tasks": 0}
    clock = Clock()
    m = tp.Manager(tp.Agent(agent.base, agent.metadata, timeout=timeout), lambda: dict(counts), clock=clock)
    m._start_loop = lambda: None   # the minute check is driven by hand here
    return m, clock, counts


def run(coro):
    return asyncio.run(coro)
