#!/usr/bin/env python3
"""Local stand-in for app.testrobin.ai while the app wakes (REQ-594), for checking the
waking page (index.html, next to this file) in a browser. Not deployed: the real
endpoints replace it.

Usage:
  python3 deploy/aws/waking-page/mock-wake.py [--port 8790] [--wake 20] [--edge-lag 0]
                                               [--scenario normal|fail|sleeping]

Contract:
  POST /_wake         202, {"state", "since", "expected_seconds", "asked"}; repeated posts cause one wake. Like
                      CloudFront's origin access control, a POST whose x-amz-content-sha256 is not its own body's
                      SHA-256 is refused with 403; like the wake function's live mode (REQ-594 step 6, the wake
                      commands' contract 3.1), only the body {"wake":"page"} asks for a wake ("asked": true); any
                      other body is answered like the status with "asked": false
  GET  /_wake/status  200, the same JSON, Cache-Control: no-store
Every other path serves the waking page (no-store) until the app is awake, then a
stand-in app page that names the path, so a deep link can be followed end to end. A POST to
such a path (an original form POST that met the waking page; TC-REQ-594-89) is answered
exactly as its GET would be, and counted apart in original_posts with its path, so a browser
check can see that entry and Retry ask with GET and never send that POST again.

Scenarios: normal wakes after --wake seconds; fail never becomes awake; sleeping starts
in "going-to-sleep" for 5 s and runs a wake posted meanwhile as soon as the sleep ends.
--edge-lag N keeps serving the waking page for N seconds after the status reads "awake",
like an edge that has not caught up yet.
--first-status changes only the first status request: hang-headers never answers,
hang-body sends the headers and part of the body and then stops, late:N answers after
N seconds with the state at that moment.
GET /_mock/stats returns counters for tests: posts (to /_wake), wakes, status_checks,
waking_pages, original_posts with original_paths, and page_times (seconds since start at
which each waking page was served).
"""
import argparse
import hashlib
import html
import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAGE = (Path(__file__).parent / "index.html").read_bytes()
WAKE_BODY = b'{"wake":"page"}'      # the page's one body (contract 3.1 and 4.2)
SLEEP_SECONDS = 5
HANG_SECONDS = 600


class Wake:
    def __init__(self, scenario, wake_seconds, edge_lag, first_status=None):
        self.lock = threading.Lock()
        self.first_status = first_status
        self.scenario = scenario
        self.wake_seconds = wake_seconds
        self.edge_lag = edge_lag
        self.stats = {"posts": 0, "wakes": 0, "status_checks": 0, "waking_pages": 0, "original_posts": 0}
        self.page_times, self.original_paths = [], []
        self.queued = False
        self.state = "going-to-sleep" if scenario == "sleeping" else "asleep"
        self.since = self.t0 = time.time()

    def _advance(self):  # the caller holds the lock
        t = time.time()
        if self.state == "going-to-sleep" and t - self.since >= SLEEP_SECONDS:
            self.state, self.since = "asleep", t
            if self.queued:
                self.queued = False
                self._start(t)
        if self.state == "waking" and self.scenario != "fail" and t - self.since >= self.wake_seconds:
            self.state, self.since = "awake", t

    def _start(self, t):
        self.state, self.since = "waking", t
        self.stats["wakes"] += 1

    def _json(self):
        return {
            "state": self.state,
            "since": datetime.fromtimestamp(self.since, timezone.utc).isoformat().replace("+00:00", "Z"),
            "expected_seconds": None if self.state == "awake" else self.wake_seconds,
        }

    def post(self, counted):
        with self.lock:
            self.stats["posts"] += 1
            self._advance()
            if counted and self.state == "asleep":
                self._start(time.time())
            elif counted and self.state == "going-to-sleep":
                self.queued = True
            return dict(self._json(), asked=counted)

    def take_first_status(self):
        """The --first-status mode for the first status request; None after that."""
        with self.lock:
            mode, self.first_status = self.first_status, None
            return mode

    def status(self):
        with self.lock:
            self.stats["status_checks"] += 1
            self._advance()
            return self._json()

    def serves_app(self):
        """True once the app is awake and the simulated edge has caught up."""
        with self.lock:
            self._advance()
            if self.state == "awake" and time.time() - self.since >= self.edge_lag:
                return True
            self.stats["waking_pages"] += 1
            self.page_times.append(round(time.time() - self.t0, 2))
            return False

    def original_post(self, path):
        """A POST to a page's path: kept apart from the wake's own POSTs."""
        with self.lock:
            self.stats["original_posts"] += 1
            self.original_paths.append(path)

    def counters(self):
        with self.lock:
            return dict(self.stats, page_times=list(self.page_times), original_paths=list(self.original_paths))


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, content_type):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, data):
        self._send(code, json.dumps(data).encode(), "application/json")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        signed = self.headers.get("x-amz-content-sha256") == hashlib.sha256(body).hexdigest()
        if self.path == "/_wake" and not signed:   # refused before the function runs, as by the origin access control
            self._json(403, {"message": "Forbidden"})
        elif self.path == "/_wake":
            self._json(202, WAKE.post(body == WAKE_BODY))
        elif self.path.startswith("/_"):
            self._send(404, b"not found", "text/plain")
        else:                                       # an original form POST: answered as its GET would be (TC-REQ-594-89)
            WAKE.original_post(self.path)
            self._page()

    def _page(self):
        """What a page's path serves: the waking page until the app is awake, then a stand-in app page."""
        if WAKE.serves_app():
            page = "<!doctype html><title>TestRobin app (mock)</title>" \
                   f"<h1>TestRobin app (mock)</h1><p id='path'>{html.escape(self.path)}</p>"
            self._send(200, page.encode(), "text/html; charset=utf-8")
        else:
            self._send(200, PAGE, "text/html; charset=utf-8")

    def do_GET(self):
        if self.path == "/_wake/status":
            mode = WAKE.take_first_status()
            if mode == "hang-headers":
                time.sleep(HANG_SECONDS)
                return
            if mode == "hang-body":
                body = json.dumps(WAKE.status()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[:5])
                self.wfile.flush()
                time.sleep(HANG_SECONDS)
                return
            if mode and mode.startswith("late:"):
                time.sleep(float(mode[5:]))
            self._json(200, WAKE.status())
        elif self.path == "/_mock/stats":
            self._json(200, WAKE.counters())
        else:
            self._page()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--wake", type=float, default=20, help="seconds a wake takes")
    parser.add_argument("--edge-lag", type=float, default=0,
                        help="seconds the waking page is still served after 'awake'")
    parser.add_argument("--scenario", choices=["normal", "fail", "sleeping"], default="normal")
    parser.add_argument("--first-status", help="hang-headers, hang-body or late:SECONDS, for the first status request only")
    args = parser.parse_args()
    if args.first_status and args.first_status not in ("hang-headers", "hang-body") and not args.first_status.startswith("late:"):
        parser.error("--first-status: hang-headers, hang-body or late:SECONDS")
    WAKE = Wake(args.scenario, args.wake, args.edge_lag, args.first_status)
    print(f"mock app.testrobin.ai on http://127.0.0.1:{args.port} "
          f"({args.scenario}, wake {args.wake}s, edge lag {args.edge_lag}s)")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
