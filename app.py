#!/usr/bin/env python3
"""Hourly cached, token-protected track proxy.

Pacific tracks come from FlyCharts (type=P); Atlantic tracks are parsed from
the FAA NAT Track NOTAM JSON feed. Both are normalized into one tracks array.
"""

import json
import logging
import os
import re
import signal
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

FLYCHARTS_URL = os.getenv(
    "FLYCHARTS_URL",
    os.getenv("UPSTREAM_URL", "https://api.flycharts.app/track"),
)
FAA_NAT_URL = os.getenv("FAA_NAT_URL", "https://nms.aim.faa.gov/datanat/nat.json")
VATSIM_NAT_URL = os.getenv("VATSIM_NAT_URL", "https://nattrak.vatsim.net/api/tracks")
ACCESS_TOKEN = os.getenv("ACCESS_TOKEN", "admin123456")
PORT = int(os.getenv("PORT", "1674"))
FETCH_MINUTE = int(os.getenv("FETCH_MINUTE", "0"))
RETRY_INTERVAL = int(os.getenv("RETRY_INTERVAL", "60"))
TICK_SECONDS = 20

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("nattrak-proxy")

shutdown = threading.Event()

FLY_HEADERS = {
    "User-Agent": "nattrak-cache-proxy/1.0",
    "Accept": "application/json",
    "Cache-Control": "no-cache",
}
# FAA's endpoint returns 403 without a Referer header.
FAA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "identity",
    "Referer": "https://nms.aim.faa.gov/",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "Connection": "close",
}
FETCH_ATTEMPTS = int(os.getenv("FETCH_ATTEMPTS", "4"))
FETCH_BACKOFF = float(os.getenv("FETCH_BACKOFF", "2"))
NAT_CACHE_FILE = os.getenv("NAT_CACHE_FILE", "/app/data/nat_cache.json")

VATSIM_HEADERS = {
    "User-Agent": "nattrak-cache-proxy/1.0",
    "Accept": "application/json",
    "Cache-Control": "no-cache",
}

TRACK_LINE = re.compile(r"^([A-Z])\s+(\S.*)$")
LEVEL_LINE = re.compile(r"^(EAST|WEST)\s+LVLS?\s+(.*)$")
TMI_RE = re.compile(r"\bTMI\s+(?:IS\s+)?(\d{1,4})\b", re.I)


def iso(ts):
    if not ts:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).astimezone().isoformat(timespec="seconds")


def clean_token(token):
    return token.strip().rstrip("-").strip()


def parse_levels(text):
    return [int(v) for v in re.findall(r"\b\d{2,3}\b", text)]


class Source:
    def __init__(self, name, url, headers, parser):
        self.name = name
        self.url = url
        self.headers = headers
        self.parser = parser
        self.lock = threading.Lock()
        self.fetched_at = None
        self.error = None
        self.note = None
        self.used_url = url
        self.tracks = []

    def fetch(self, url=None, headers=None, parser=None, note=None):
        url = url or self.url
        headers = headers or self.headers
        parser = parser or self.parser
        last_error = None
        for attempt in range(1, FETCH_ATTEMPTS + 1):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = resp.read()
                break
            except Exception as exc:
                last_error = exc
                log.warning(
                    "fetch %s attempt %d/%d failed: %s: %s",
                    self.name, attempt, FETCH_ATTEMPTS, type(exc).__name__, exc,
                )
                if attempt < FETCH_ATTEMPTS:
                    time.sleep(FETCH_BACKOFF)
        else:
            raise last_error
        if not body.strip():
            raise ValueError("empty response body")
        data = json.loads(body)
        if not isinstance(data, list):
            raise ValueError("expected a JSON array")
        tracks = parser(data)
        with self.lock:
            self.tracks = tracks
            self.fetched_at = time.time()
            self.error = None
            self.note = note
            self.used_url = url
        return len(tracks)

    def fail(self, error):
        with self.lock:
            self.error = str(error)

    def snapshot(self):
        with self.lock:
            return list(self.tracks), self.fetched_at, self.error, self.note


def parse_flycharts_pacific(data):
    tracks = []
    for item in data:
        if item.get("type") != "P":
            continue
        bound = str(item.get("bound") or "").upper()
        direction = bound if bound in ("E", "W") else None
        altitudes = list(item.get("altitudes") or [])
        tracks.append(
            {
                "region": "PAC",
                "code": item.get("code"),
                "name": item.get("name"),
                "direction": direction,
                "route": list(item.get("route") or []),
                "levels": altitudes,
                "east_levels": altitudes if direction == "E" else [],
                "west_levels": altitudes if direction == "W" else [],
                "nar": [],
                "eur_routes": [],
                "valid_from": item.get("valid_from"),
                "valid_to": item.get("valid_to"),
            }
        )
    return tracks


def parse_flycharts_nat(data):
    """FlyCharts type=N NAT tracks, without time filtering."""
    tracks = []
    for item in data:
        if item.get("type") != "N":
            continue
        bound = str(item.get("bound") or "").upper()
        direction = bound if bound in ("E", "W") else None
        levels = sorted(
            int(a) // 100
            for a in (item.get("altitudes") or [])
            if isinstance(a, (int, float))
        )
        tracks.append(
            {
                "region": "NAT",
                "code": item.get("code"),
                "name": item.get("name"),
                "direction": direction,
                "route": list(item.get("route") or []),
                "levels": levels,
                "east_levels": levels if direction == "E" else [],
                "west_levels": levels if direction == "W" else [],
                "nar": [],
                "eur_routes": [],
                "valid_from": item.get("valid_from"),
                "valid_to": item.get("valid_to"),
                "via": "flycharts",
            }
        )
    return tracks


def merge_nat_tracks(primary, extra):
    """FAA entries must come first; other sources only fill gaps, never override FAA."""
    merged = list(primary)
    seen = {(t.get("code"), t.get("direction")) for t in merged}
    for track in extra:
        key = (track.get("code"), track.get("direction"))
        if key in seen:
            continue
        seen.add(key)
        merged.append(track)
    return merged


class NatDayCache:
    """Keep NAT tracks published on the current UTC day, even after FAA drops them."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {}
        self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict):
                self.data = obj
        except FileNotFoundError:
            pass
        except Exception as exc:
            log.warning("load NAT cache failed: %s: %s", type(exc).__name__, exc)

    def save(self):
        try:
            directory = os.path.dirname(self.path) or "."
            os.makedirs(directory, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception as exc:
            log.warning("save NAT cache failed: %s: %s", type(exc).__name__, exc)

    def merge(self, tracks):
        today = datetime.now(timezone.utc).date()
        key = today.isoformat()
        fresh = [t for t in tracks if str(t.get("valid_from") or "").startswith(key)]
        with self.lock:
            cached = self.data.get(key, [])
            merged = merge_nat_tracks(fresh, cached)
            cutoff = (today - timedelta(days=1)).isoformat()
            self.data = {k: v for k, v in self.data.items() if k >= cutoff}
            self.data[key] = merged
            self.save()
            return list(merged)


nat_cache = NatDayCache(NAT_CACHE_FILE)


def parse_notam_tracks(text):
    """Extract track blocks from one concatenated NAT Track NOTAM message."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    tracks = []
    current = None
    in_remarks = False

    for raw in normalized.split("\n"):
        line = raw.strip()
        upper = line.upper()
        if upper.startswith("PART ") or upper.startswith("END OF PART"):
            current = None
            continue
        if upper.startswith("REMARKS"):
            in_remarks = True
            current = None
            continue

        match = TRACK_LINE.match(upper)
        if match and not in_remarks:
            route = [clean_token(t) for t in match.group(2).split()]
            current = {
                "code": match.group(1),
                "route": [t for t in route if t],
                "east_levels": [],
                "west_levels": [],
                "nar": [],
                "eur_routes": [],
            }
            tracks.append(current)
            continue

        if current is None:
            continue

        match = LEVEL_LINE.match(upper)
        if match:
            levels = parse_levels(match.group(2))
            if match.group(1) == "EAST":
                current["east_levels"] = levels
            else:
                current["west_levels"] = levels
            continue

        if upper.startswith("NAR "):
            current["nar"] = [t for t in (clean_token(v) for v in upper[4:].split()) if t]
            continue

        if upper.startswith("EUR RTS"):
            current["eur_routes"] = [
                t for t in (clean_token(v) for v in upper[7:].split())
                if t and t not in ("EAST", "WEST", "NIL")
            ]

    return tracks


def parse_faa_nat(data):
    groups = {}
    for item in data:
        key = (
            item.get("origin_id") or "",
            item.get("start_datetime") or "",
            item.get("end_datetime") or "",
            item.get("notam_number_formatted") or "",
        )
        groups.setdefault(key, []).append(item)

    tracks = []
    for key, parts in groups.items():
        parts.sort(key=lambda item: int(item.get("part_no") or 0))
        message = "\n".join(item.get("condition_message") or "" for item in parts)
        tmi_match = TMI_RE.search(message)
        tmi = int(tmi_match.group(1)) if tmi_match else None
        for track in parse_notam_tracks(message):
            east = track["east_levels"]
            west = track["west_levels"]
            track["direction"] = (
                "E" if east and not west else "W" if west and not east else "B" if east and west else None
            )
            track["levels"] = east or west
            track.update(
                {
                    "region": "NAT",
                    "origin": key[0],
                    "notam": key[3],
                    "valid_from": key[1],
                    "valid_to": key[2],
                }
            )
            if tmi is not None:
                track["tmi"] = tmi
            tracks.append(track)
    return tracks


def parse_vatsim_nat(data):
    tracks = []
    for item in data:
        code = str(item.get("identifier") or "").upper()
        bound = str(item.get("direction") or "").upper()
        direction = {"WEST": "W", "EAST": "E"}.get(bound)
        levels = sorted(
            int(a) // 100
            for a in (item.get("flight_levels") or [])
            if isinstance(a, (int, float))
        )
        route = [t for t in (clean_token(v) for v in str(item.get("last_routeing") or "").split()) if t]
        tracks.append(
            {
                "region": "NAT",
                "code": code,
                "name": None,
                "direction": direction,
                "route": route,
                "levels": levels,
                "east_levels": levels if direction == "E" else [],
                "west_levels": levels if direction == "W" else [],
                "nar": [],
                "eur_routes": [],
                "valid_from": item.get("valid_from"),
                "valid_to": item.get("valid_to"),
                "via": "vatsim",
            }
        )
    return tracks


pacific = Source("pacific", FLYCHARTS_URL, FLY_HEADERS, parse_flycharts_pacific)
atlantic = Source("atlantic", FAA_NAT_URL, FAA_HEADERS, parse_faa_nat)


class Cache:
    def __init__(self):
        self.lock = threading.Lock()
        self.body = b""
        self.fetched_at = None
        self.error = None

    def update(self, body):
        with self.lock:
            self.body = body
            self.fetched_at = time.time()
            self.error = None

    def fail(self, error):
        with self.lock:
            self.error = str(error)

    def snapshot(self):
        with self.lock:
            return self.body, self.fetched_at, self.error


cache = Cache()


def track_sort_key(track):
    region_order = 0 if track.get("region") == "NAT" else 1
    direction_order = {"E": 0, "W": 1, "B": 2}.get(track.get("direction"), 3)
    return region_order, direction_order, track.get("code") or ""


def build_payload():
    pac_tracks, pac_at, pac_err, pac_note = pacific.snapshot()
    nat_tracks, nat_at, nat_err, nat_note = atlantic.snapshot()
    sources = {
        "pacific": {"url": FLYCHARTS_URL, "fetched_at": iso(pac_at), "count": len(pac_tracks)},
        "atlantic": {"url": FAA_NAT_URL, "fetched_at": iso(nat_at), "count": len(nat_tracks)},
    }
    if pac_err:
        sources["pacific"]["error"] = pac_err
    if nat_err:
        sources["atlantic"]["error"] = nat_err
    if pac_note:
        sources["pacific"]["note"] = pac_note
    if nat_note:
        sources["atlantic"]["note"] = nat_note
        sources["atlantic"]["url"] = atlantic.used_url
        sources["atlantic"]["fallback"] = True
    return {
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sources": sources,
        "tracks": sorted(nat_tracks + pac_tracks, key=track_sort_key),
    }


def refresh(reason):
    errors = []
    succeeded = 0

    try:
        count = pacific.fetch()
    except Exception as exc:
        pacific.fail(exc)
        errors.append(f"pacific: {type(exc).__name__}: {exc}")
        log.warning("fetch pacific failed (%s): %s: %s", reason, type(exc).__name__, exc)
    else:
        succeeded += 1
        log.info("fetched pacific: %d tracks (%s)", count, reason)

    nat_attempts = (
        (atlantic.url, atlantic.headers, atlantic.parser, None),
        (
            FLYCHARTS_URL,
            FLY_HEADERS,
            parse_flycharts_nat,
            "FAA feed unavailable; using all flycharts type=N tracks",
        ),
        (
            VATSIM_NAT_URL,
            VATSIM_HEADERS,
            parse_vatsim_nat,
            "FAA and flycharts unavailable; using VATSIM NAT tracks",
        ),
    )
    nat_error = None
    for url, headers, parser, note in nat_attempts:
        try:
            count = atlantic.fetch(url=url, headers=headers, parser=parser, note=note)
            if count == 0:
                raise ValueError("upstream returned no NAT tracks")
        except Exception as exc:
            if nat_error is None:
                nat_error = exc
            log.warning(
                "fetch atlantic via %s failed (%s): %s: %s",
                url, reason, type(exc).__name__, exc,
            )
            continue
        if note:
            log.warning("atlantic using backup %s (%s)", url, reason)
        merged_all = nat_cache.merge(atlantic.snapshot()[0])
        with atlantic.lock:
            atlantic.tracks = merged_all
        succeeded += 1
        log.info("fetched atlantic: %d tracks via %s (%s)", len(merged_all), url, reason)
        break
    else:
        atlantic.fail(nat_error)
        errors.append(f"atlantic: {type(nat_error).__name__}: {nat_error}")

    if not succeeded:
        cache.fail("; ".join(errors))
        return False
    payload = build_payload()
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    cache.update(body)
    log.info("cached %d bytes, %d tracks (%s)", len(body), len(payload["tracks"]), reason)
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
    server_version = "nattrak-track-proxy/2.0"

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
        body, fetched_at, error = cache.snapshot()
        if not body:
            self.respond(503, json.dumps({"error": "no cached data", "detail": error}))
            return
        self.respond(
            200,
            body,
            headers={
                "X-Upstream-Fetched-At": iso(fetched_at),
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
        "starting: pacific=%s atlantic=%s port=%d fetch_minute=%d token configured=%s",
        FLYCHARTS_URL,
        FAA_NAT_URL,
        PORT,
        FETCH_MINUTE,
        bool(ACCESS_TOKEN),
    )
    ok = refresh("startup")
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
