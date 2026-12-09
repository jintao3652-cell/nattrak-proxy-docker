#!/usr/bin/env python3
"""Scheduled, token-protected reverse proxy for the NATTRAK tracks API."""

import json
import logging
import os
import signal
import threading
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

UPSTREAM_URL = os.getenv("UPSTREAM_URL", "https://nattrak.vatsim.net/api/tracks")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "admin123456")
PORT = int(os.getenv("PORT", "1674"))
FETCH_MINUTE = int(os.getenv("FETCH_MINUTE", "40"))
RETRY_INTERVAL = int(os.getenv("RETRY_INTERVAL", "60"))
TICK_SECONDS = 20

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("nattrak-proxy")

shutdown = threading.Event()


class Cache:
    def __init__(self):
        self.lock = threading.Lock()
        self.body = b""
        self.content_type = "application/json; charset=utf-8"
        self.fetched_at = None
        self.error = None

    def update(self, body, content_type):
        with self.lock:
            self.body = body
            self.content_type = content_type
            self.fetched_at = time.time()
            self.error = None

    def fail(self, error):
        with self.lock:
            self.error = str(error)

    def snapshot(self):
        with self.lock:
            return self.body, self.content_type, self.fetched_at, self.error


cache = Cache()


def fetch_upstream():
    req = urllib.request.Request(
        UPSTREAM_URL,
        headers={
            "User-Agent": "nattrak-cache-proxy/1.0",
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        content_type = resp.headers.get("Content-Type", "application/json; charset=utf-8")
    if not body.strip():
        raise ValueError("upstream returned an empty body")
    json.loads(body)  # refuse to cache an HTML error page
    return body, content_type


def refresh(reason):
    try:
        body, content_type = fetch_upstream()
    except Exception as exc:
        cache.fail(exc)
        log.warning("fetch failed (%s): %s: %s", reason, type(exc).__name__, exc)
        return False
    cache.update(body, content_type)
    fetched = datetime.fromtimestamp(cache.fetched_at, timezone.utc).astimezone()
    log.info("fetched %d bytes (%s), cached at %s", len(body), reason, fetched.isoformat())
    return True


def scheduler(initial_hour=None):
    last_success_hour = initial_hour
    last_attempt = 0.0
    while not shutdown.is_set():
        now = datetime.now()
        hour_key = (now.year, now.month, now.day, now.hour)
        if (
            hour_key != last_success_hour
            and now.minute >= FETCH_MINUTE
            and time.time() - last_attempt >= RETRY_INTERVAL
        ):
            last_attempt = time.time()
            if refresh("scheduled"):
                last_success_hour = hour_key
        shutdown.wait(TICK_SECONDS)


class Handler(BaseHTTPRequestHandler):
    server_version = "nattrak-cache-proxy/1.0"

    def token_ok(self):
        query = parse_qs(urlsplit(self.path).query)
        token = query.get("token", [None])[0]
        if token is None:
            token = self.headers.get("X-Token")
        if token is None:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                token = auth[7:].strip()
        return token == ACCESS_TOKEN

    def respond(self, code, body, content_type="application/json; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def serve_cache(self):
        if not self.token_ok():
            self.respond(
                401,
                json.dumps({"error": "unauthorized", "hint": "append ?token=<ACCESS_TOKEN>"}),
                headers={"WWW-Authenticate": "Bearer"},
            )
            return
        body, content_type, fetched_at, error = cache.snapshot()
        if not body:
            self.respond(
                503,
                json.dumps({"error": "no cached data", "detail": error}),
            )
            return
        fetched = datetime.fromtimestamp(fetched_at, timezone.utc).astimezone().isoformat()
        self.respond(
            200,
            body,
            content_type,
            {
                "X-Upstream-Fetched-At": fetched,
                "X-Cache": "HIT",
                "Cache-Control": "no-store",
            },
        )

    do_GET = serve_cache
    do_HEAD = serve_cache

    def do_POST(self):
        self.respond(405, json.dumps({"error": "method not allowed"}), headers={"Allow": "GET, HEAD"})

    def log_message(self, fmt, *args):
        log.info("%s - %s", self.address_string(), fmt % args)


def main():
    log.info(
        "starting: upstream=%s port=%d fetch_minute=%d token configured=%s",
        UPSTREAM_URL,
        PORT,
        FETCH_MINUTE,
        bool(ACCESS_TOKEN),
    )
    ok = refresh("startup")  # serve data immediately; scheduler will refresh at :40
    now = datetime.now()
    initial_hour = (
        (now.year, now.month, now.day, now.hour)
        if ok and now.minute >= FETCH_MINUTE
        else None
    )
    threading.Thread(target=scheduler, args=(initial_hour,), name="scheduler", daemon=True).start()

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True

    def stop(_signum, _frame):
        shutdown.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        log.info("stopped")


if __name__ == "__main__":
    main()
