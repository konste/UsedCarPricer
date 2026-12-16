"""Bounded Auto.dev v2 client and private inventory history."""
from collections import Counter
from datetime import UTC, datetime, timedelta
import hashlib
from http.client import HTTPException
import json
import math
import re
import sqlite3
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


BASE = "https://api.auto.dev"
ZIP = "98034"
# 2024 US Census ZCTA Gazetteer internal point (latitude, longitude).
CENTER = (47.715809, -122.213748)
MONTHLY_LIMIT = 950
MILESTONE_LIMIT = 42
VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
BASELINE = "2026-12-16T04:51:38+00:00"
ROADSTERS = r"roadster|convertible|cabrio|drophead|miata|mx[ -]?5|spider|spyder|boxster|\bz4\b|\bz8\b|\bslc\b|\b124\b"
PASSENGER_CLASSES = r"\b(car|sedan|hatchback|wagon|coupe|suv|crossover|minivan)\b"


class Stop(Exception):
    """A safe error message suitable for a public workflow log."""


class ApiError(Stop):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Auto.dev response: {status}")


def now():
    return datetime.now(UTC)


class State:
    def __init__(self, path, checkpoint=lambda: None, clock=now):
        self.checkpoint = checkpoint
        self.clock = clock
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS api_attempts (
                id TEXT PRIMARY KEY, at TEXT NOT NULL, campaign TEXT NOT NULL,
                probe TEXT NOT NULL, outcome TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS attempts_at ON api_attempts(at);
            CREATE TABLE IF NOT EXISTS scans (
                id INTEGER PRIMARY KEY, probe TEXT NOT NULL, started_at TEXT NOT NULL,
                status TEXT NOT NULL, pages INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS vehicles (vin TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS observations (
                scan_id INTEGER NOT NULL REFERENCES scans(id),
                vin TEXT NOT NULL REFERENCES vehicles(vin),
                fingerprint TEXT NOT NULL, observed_at TEXT NOT NULL,
                seller_id TEXT, geography TEXT NOT NULL, price REAL NOT NULL,
                listing TEXT NOT NULL,
                PRIMARY KEY (scan_id, vin, fingerprint)
            );
            CREATE INDEX IF NOT EXISTS observations_vin ON observations(vin, observed_at);
            CREATE VIEW IF NOT EXISTS latest_seller_observations AS
            SELECT vin, scan_id, observed_at, seller_id, geography, price, listing
            FROM (
                SELECT observations.*, row_number() OVER (
                    PARTITION BY vin, coalesce(seller_id, json_extract(listing, '$.seller'),
                                               json_extract(listing, '$.vdp'), fingerprint)
                    ORDER BY observed_at DESC, rowid DESC
                ) AS seller_rank FROM observations
            ) WHERE seller_rank=1;
        """)
        with self.db:
            self.db.executemany(
                "INSERT OR IGNORE INTO api_attempts VALUES (?, ?, 'baseline', 'initial_probe', 'reported')",
                [(f"baseline-49721570590-{i}", BASELINE) for i in range(1, 9)],
            )

    def usage(self):
        cut = (self.clock() - timedelta(days=31)).isoformat()
        return self.db.execute(
            """SELECT count(CASE WHEN at >= ? THEN 1 END),
                      count(CASE WHEN campaign = 'milestone-1' THEN 1 END)
               FROM api_attempts""", (cut,),
        ).fetchone()

    def reserve(self, attempt_id, probe):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            monthly, milestone = self.usage()
            if monthly >= MONTHLY_LIMIT or milestone >= MILESTONE_LIMIT:
                raise Stop("Persistent Auto.dev request ceiling reached")
            self.db.execute(
                "INSERT INTO api_attempts VALUES (?, ?, 'milestone-1', ?, 'reserved')",
                (attempt_id, self.clock().isoformat(), probe),
            )
        # In Actions, this push must succeed before the request can leave the runner.
        self.checkpoint()

    def outcome(self, attempt_id, outcome):
        with self.db:
            self.db.execute("UPDATE api_attempts SET outcome=? WHERE id=?", (outcome, attempt_id))

    def start_scan(self, probe):
        with self.db:
            return self.db.execute(
                "INSERT INTO scans (probe, started_at, status) VALUES (?, ?, 'in_progress')",
                (probe, self.clock().isoformat()),
            ).lastrowid

    def scan_progress(self, scan, status, pages):
        with self.db:
            self.db.execute("UPDATE scans SET status=?, pages=? WHERE id=?", (status, pages, scan))

    def save_page(self, scan, rows):
        with self.db:
            self.save_observations(scan, rows, self.clock().isoformat())

    def import_baseline(self, rows):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.db.execute("SELECT 1 FROM scans WHERE probe='baseline_49721570590'").fetchone():
                return False
            scan = self.db.execute(
                "INSERT INTO scans (probe, started_at, status, pages) VALUES (?, ?, 'complete', 8)",
                ("baseline_49721570590", BASELINE),
            ).lastrowid
            self.save_observations(scan, rows, BASELINE)
        return True

    def save_observations(self, scan, rows, observed_at):
        for row in rows:
            listing = json.dumps(row, sort_keys=True, allow_nan=False)
            fingerprint = hashlib.sha256(listing.encode()).hexdigest()
            self.db.execute("INSERT OR IGNORE INTO vehicles VALUES (?)", (row["vin"],))
            self.db.execute(
                "INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (scan, row["vin"], fingerprint, observed_at, row["seller_id"],
                 row["geography"], row["price"], listing),
            )


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Redirects could leak the bearer or make an unmetered request.
        return None


class Client:
    def __init__(self, key, state, run_id, open_request=None, sleep=time.sleep):
        self.key = key
        self.state = state
        self.run_id = run_id
        self.open_request = open_request or build_opener(NoRedirect()).open
        self.sleep = sleep
        self.attempts = 0
        self.outcomes = Counter()
        self.provider_ceiling = False

    def get(self, path, probe, query=None):
        if not re.fullmatch(r"/listings|/(listings|vin)/[A-HJ-NPR-Z0-9]{17}", path):
            raise Stop("Unapproved Auto.dev route")
        url = BASE + path + ("?" + urlencode(query) if query else "")
        for retry in range(2):
            if self.provider_ceiling:
                raise Stop("Auto.dev usage headers indicate the project ceiling was reached")
            if self.attempts:
                self.sleep(0.25 if not retry else 1)
            attempt_id = f"{self.run_id}-{self.attempts + 1}"
            self.state.reserve(attempt_id, probe)
            self.attempts += 1
            status = "transport"
            try:
                request = Request(url, headers={"Authorization": "Bearer " + self.key, "Accept": "application/json"})
                with self.open_request(request, timeout=20) as response:
                    status = "success"
                    used = usage_header(response.headers, "X-Usage-Used")
                    remaining = usage_header(response.headers, "X-Usage-Remaining")
                    limit = usage_header(response.headers, "X-Usage-Limit")
                    if used is None and limit is not None and remaining is not None:
                        used = limit - remaining
                    self.provider_ceiling = remaining == 0 or (used is not None and used >= MONTHLY_LIMIT)
                    try:
                        payload = json.load(response)
                    except (ValueError, UnicodeError):
                        status = "invalid_json"
                        raise ApiError(status) from None
                    if not isinstance(payload, dict):
                        status = "invalid_shape"
                        raise ApiError(status)
                    return payload
            except HTTPError as exc:
                status = str(exc.code)
                exc.close()
                # Quota/rate limit and auth errors stop the entire campaign.
                if exc.code in (401, 402, 429):
                    raise Stop(f"Auto.dev returned HTTP {exc.code}; stopped") from None
                if exc.code not in (500, 502, 503, 504) or retry:
                    raise ApiError(status) from None
            except (HTTPException, URLError, OSError):
                status = "transport"
                if retry:
                    raise ApiError(status) from None
            finally:
                self.state.outcome(attempt_id, status)
                self.outcomes[status] += 1


def usage_header(headers, field):
    try:
        value = int(headers.get(field, ""))
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def text(value):
    return value.strip()[:250] if isinstance(value, str) and value.strip() else None


def vin_of(row):
    if not isinstance(row, dict):
        return None
    vehicle = row.get("vehicle")
    nested = vehicle.get("vin") if isinstance(vehicle, dict) else None
    vin = text(nested or row.get("vin"))
    vin = vin.upper() if vin else None
    return vin if vin and VIN.fullmatch(vin) else None


def distance_miles(location):
    if not isinstance(location, (list, tuple)) or len(location) != 2:
        return None
    lon, lat = location
    if type(lon) not in (int, float) or type(lat) not in (int, float):
        return None
    if not (-180 <= lon <= 180 and -90 <= lat <= 90) or (lon == 0 and lat == 0):
        return None
    lat, lon, center_lat, center_lon = map(math.radians, (lat, lon, *CENTER))
    chord = math.sin((lat - center_lat) / 2)**2 + (
        math.cos(lat) * math.cos(center_lat) * math.sin((lon - center_lon) / 2)**2
    )
    return 3958.76 * 2 * math.asin(math.sqrt(min(1, chord)))


def detail_url(value):
    if not isinstance(value, str) or len(value) > 4096 or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(value)
        if not url.hostname or url.scheme not in ("https", "http") or url.username or url.password:
            return None
        params = parse_qs(url.query) | parse_qs(url.fragment)
    except ValueError:
        return None
    if any(re.search(r"token|secret|password|api.?key|auth|email|phone|session|signature", k, re.I) for k in params):
        return None
    return value


def normalize(row):
    vin = vin_of(row)
    if not vin:
        return None, "no_valid_vin"
    vehicle, retail = row.get("vehicle"), row.get("retailListing")
    if not isinstance(vehicle, dict) or not isinstance(retail, dict):
        return None, "missing_vehicle_or_retail"
    year, price = vehicle.get("year"), retail.get("price")
    if type(year) is not int or year < 2023 or type(price) not in (int, float) or not 1 <= price <= 20000:
        return None, "outside_year_or_price"
    if retail.get("used") is not True:
        return None, "used_unconfirmed"
    body = " ".join(str(vehicle.get(k) or "") for k in ("model", "bodyStyle", "style", "type", "series"))
    if re.search(ROADSTERS, body, re.I):
        return None, "roadster_or_convertible"
    if not re.search(PASSENGER_CLASSES, body, re.I):
        return None, "passenger_body_unconfirmed"
    miles = distance_miles(row.get("location"))
    geography = "unknown" if miles is None else "local" if miles <= 50 else "shipping_or_travel_required"
    seller_id = text(retail.get("dealerId"))
    return {
        "vin": vin, "year": year, "make": text(vehicle.get("make")),
        "model": text(vehicle.get("model")), "trim": text(vehicle.get("trim")),
        "body": text(vehicle.get("style")) or text(vehicle.get("bodyStyle")),
        "price": price, "mileage": retail.get("miles") if type(retail.get("miles")) is int else None,
        "seller_id": seller_id, "seller": text(retail.get("dealer")),
        "city": text(retail.get("city")), "state": text(retail.get("state")), "zip": text(retail.get("zip")),
        "vdp": detail_url(retail.get("vdp")),
        "distance_miles": round(miles, 2) if miles is not None else None, "geography": geography,
        "source_created_at": text(row.get("createdAt")), "source_updated_at": text(row.get("updatedAt")),
    }, None


def next_position(link):
    """Use server cursors, with original trusted filters reapplied."""
    if not link:
        return None
    try:
        u = urlsplit(link)
        if (u.scheme, u.netloc) not in (("", ""), ("https", "api.auto.dev")) or u.path != "/listings":
            raise ValueError()
        params = parse_qs(u.query)
        keys = [k for k in ("cursor", "page") if k in params]
        if len(keys) != 1 or len(params[keys[0]]) != 1:
            raise ValueError()
        key = keys[0]
        value = params[key][0]
        if key == "page" and not re.fullmatch(r"[1-9][0-9]{0,6}", value):
            raise ValueError()
        return key, value
    except (AttributeError, TypeError, ValueError):
        raise ApiError("invalid_pagination") from None
