#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-only
"""Dashboard renderer for the 200x200 1-bit e-paper display.

GET /dashboard_200x200.png?t=21.4&rh=48&bat=3.92&view=auto
  t     room temperature, °C   (from the board's SHTC3)
  rh    relative humidity, %
  bat   battery voltage, V
  view  auto  the next event today, large, then the rest of today; if nothing is left today,
              the next day with events within 6 days. Spare rows show the following days.
        week  overview: the next six days that have events, one row each, up to 4 weeks ahead
        tfl   next departures from nearby stations, with line status underneath
Text is never drawn below 18 px (about 2 mm on this panel); ordinary rows are 20 px. See FS_*.
Missing, empty or implausible values are drawn as "--".
GET /healthz  -> JSON with the age of each data source (for probes / monitoring).
When RENDERER_API_KEY is set, both endpoints require Authorization: Bearer <key>.

Values are quantised before drawing (QUANT_*). The board only refreshes the panel when the
rendered bitmap changes, so jitter below these steps costs no refresh, no battery, no flashing.

Upstream data (calendars, TfL) is fetched by a background thread and served from memory, so a
request never waits on the network: the board's HTTP timeout is only a few seconds. Each source
keeps its last good copy when a fetch fails; data older than *_STALE_AFTER is marked on screen.

Environment:
  RENDERER_BIND, RENDERER_PORT   listen address and port (default 127.0.0.1:8080).
  RENDERER_API_KEY  secret bearer token (generate with openssl rand -hex 32).
                    Required for wildcard and public addresses.
  CALENDAR_ICS_URL  Google Calendar "Secret address in iCal format"; several: comma-separated.
                    Unset: placeholder events.
  DEPARTURE_STOPS   TfL StopPoint IDs, comma-separated (default: Westminster, 940GZZLUWSM).
  DEPARTURE_DIRECTION  northbound/southbound/eastbound/westbound. Platforms that name no
                    direction are kept. Empty (default): every direction.
  WALK_MINUTES      hide departures sooner than this (time to walk to the stop; default 0).
  COMMUTE_WINDOW    when the default view may also list departures, e.g. "Mon-Fri 08:00-09:00".
                    Empty (default) disables this; the dedicated TfL view is always available.
  TFL_LINES         lines whose status is always summarised (ids or names, e.g. "elizabeth");
                    the lines at DEPARTURE_STOPS are always included.
  TFL_APP_KEY       optional TfL API key.
  WEATHER_LAT/LON   forecast location (default Westminster). Weather is from Open-Meteo:
                    today's high in the header; from 18:00, tomorrow's, marked with its weekday.
  TFL_API, WEATHER_API   override API base URLs (testing).

From the renderer/ directory:
Run:      python3 renderer.py [--port 8080] [--bind 127.0.0.1] [--font-dir DIR]
Preview:  python3 renderer.py --render out.png [--view tfl] [--now 2026-11-02T08:00] [--bat 3.5]
Debug:    python3 renderer.py --dump [--now ...] [--days 7]  (prints private events)
The server speaks plain HTTP. Put it behind an HTTPS proxy for remote access.
"""
import argparse
import concurrent.futures
import functools
import hmac
import io
import ipaddress
import json
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import icalendar
from dateutil.rrule import rrulestr
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("renderer")

W = H = 200
TZ = ZoneInfo("Europe/London")
VIEWS = ("auto", "week", "tfl")

CAL_URLS = [u.strip() for u in os.environ.get("CALENDAR_ICS_URL", "").split(",") if u.strip()]
CAL_REFRESH = 300            # s between calendar fetches
CAL_STALE_AFTER = 3600       # s; older calendar data gets a marker in the header
LOOKAHEAD_DAYS = 6           # auto view: how far ahead to look for the next day with events
ITEM_DAYS = 2 * LOOKAHEAD_DAYS + 1   # events needed: that day, plus the days listed after it
OVERVIEW_DAYS = 28           # overview: how far ahead to look for days with events
CAL_MAX_BYTES = 20 << 20     # refuse absurdly large feeds instead of eating memory

TFL_API = os.environ.get("TFL_API", "https://api.tfl.gov.uk").rstrip("/")
TFL_APP_KEY = os.environ.get("TFL_APP_KEY", "")
TFL_MODES = "tube,elizabeth-line,overground,dlr"
TFL_LINES = [l.strip().lower() for l in os.environ.get("TFL_LINES", "").split(",") if l.strip()]
TFL_REFRESH = 120            # s between TfL fetches
TFL_STALE_AFTER = 900        # s; older line status is treated as unknown, not as "good"
# statusSeverity values. Anything outside these two sets is a problem worth a warning bar.
TFL_STATUS_OK = {10, 12, 13, 18, 19}     # good service, station-access notes, information
TFL_STATUS_CLOSED = {16, 20}             # not running / closed (overnight): stated, not a warning
STOP_LINES_REFRESH = 6 * 3600            # s between look-ups of which lines serve DEPARTURE_STOPS
RETRY_AFTER = 120                        # s before the first retry of a source whose fetch failed

DEPARTURE_STOPS = [s.strip() for s in os.environ.get("DEPARTURE_STOPS", "940GZZLUWSM").split(",")
                   if s.strip()]
DEPARTURES_REFRESH = 60      # s between arrivals fetches
DEPARTURES_STALE_AFTER = 300 # s; older departure data shows its age
DEPARTURES_PER_PLATFORM = 2  # so one busy line doesn't crowd out the others
DEPARTURE_DIRECTION = os.environ.get("DEPARTURE_DIRECTION", "").strip().lower()
COMPASS = ("northbound", "southbound", "eastbound", "westbound")
LINE_BADGES = {"bakerloo": "B", "central": "C", "circle": "Ci", "district": "D", "dlr": "DLR",
               "elizabeth": "E", "hammersmith-city": "H", "jubilee": "J", "metropolitan": "M",
               "northern": "N", "piccadilly": "P", "victoria": "V", "waterloo-city": "W"}


def _env_number(name, default, kind=float):
    try:
        return kind(os.environ.get(name, default))
    except ValueError:
        logging.getLogger("renderer").warning("ignoring invalid %s=%r", name, os.environ.get(name))
        return kind(default)


WALK_MINUTES = _env_number("WALK_MINUTES", "0", int)
WEATHER_API = os.environ.get("WEATHER_API", "https://api.open-meteo.com").rstrip("/")
WEATHER_LAT = _env_number("WEATHER_LAT", "51.501")      # Westminster, London
WEATHER_LON = _env_number("WEATHER_LON", "-0.125")
WEATHER_REFRESH = 1800       # s between forecast fetches
WEATHER_EVENING_HOUR = 18    # from this hour the header shows tomorrow's forecast

FETCH_TIMEOUT = 15           # s per upstream request (background threads only)
QUANT_TEMP = 0.5             # °C
QUANT_RH = 5                 # %
QUANT_BATTERY = 0.05         # V; keeps the gauge and the low-battery bar from flickering
LOW_BATTERY_V = 3.55         # below this the footer turns into a warning
# Plausible sensor ranges; anything outside is treated as missing rather than drawn.
SANE = {"t": (-40.0, 85.0), "rh": (0.0, 100.0), "bat": (2.0, 5.0)}
# Rough Li-ion curve: (volts, percent). Good enough for a 4-bar gauge.
LIPO_CURVE = [(3.30, 0), (3.60, 10), (3.70, 30), (3.80, 50), (3.95, 75), (4.10, 95), (4.20, 100)]
FONT_DIRS = ["/usr/share/fonts/dejavu-sans-fonts", "/usr/share/fonts/truetype/dejavu",
             "/usr/share/fonts/dejavu"]


# --- Upstream fetching ----------------------------------------------------------------------

def _calendar_label(url):
    """Never include any part of a private feed URL in logs or /healthz."""
    return f"calendar-{CAL_URLS.index(url) + 1}"


def _error_kind(error):
    """Exception messages can contain feed URLs, API keys or calendar data."""
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    return type(error).__name__


def _http_get(url, limit=CAL_MAX_BYTES):
    req = urllib.request.Request(url, headers={"User-Agent": "epaper-renderer/1"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
        body = r.read(limit + 1)
    if len(body) > limit:
        raise ValueError(f"response larger than {limit} bytes")
    return body


class Store:
    """Last good copy of every upstream source plus derived data, swapped atomically."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cals = {}          # url -> (fetched_at_epoch, Calendar)
        self.tfl = None         # (fetched_at_epoch, [(name, id, severity, description)])
        self.items = None       # (lo, hi, [item]) precomputed occurrences
        self.cal_errors = {}    # url -> last error string
        self.weather = None     # (fetched_at_epoch, {date: (code, tmax, tmin, rain_pct)})
        self.departures = {}    # stop id -> (fetched_at_epoch, station name, [departure])
        self.stop_lines = {}    # stop id -> ids of the lines that serve it (looked up, or seen)

    def refresh_calendars(self):
        """Fetch all calendars in parallel: one slow feed doesn't hold up the others.
        Like every refresh_* method, returns False if anything failed (so it is retried sooner)."""
        if not CAL_URLS:
            return True
        with concurrent.futures.ThreadPoolExecutor(min(8, len(CAL_URLS))) as ex:
            return all(list(ex.map(self._refresh_calendar, CAL_URLS)))

    def _refresh_calendar(self, url):
        try:
            body = _http_get(url)
            if not body.lstrip().startswith(b"BEGIN:VCALENDAR"):
                raise ValueError("not an iCalendar file (wrong URL? use the secret iCal address)")
            cal = icalendar.Calendar.from_ical(body)
            with self.lock:
                self.cals[url] = (time.time(), cal)
                self.cal_errors.pop(url, None)
            self.recompute_items()        # don't wait for slower feeds before using this one
            return True
        except Exception as e:
            reason = _error_kind(e)
            with self.lock:
                self.cal_errors[url] = reason
            log.warning("calendar fetch failed for %s: %s", _calendar_label(url), reason)
            return False

    def refresh_tfl(self):
        url = f"{TFL_API}/Line/Mode/{TFL_MODES}/Status"
        if TFL_APP_KEY:
            url += f"?app_key={TFL_APP_KEY}"
        try:
            data = json.loads(_http_get(url, limit=5 << 20))
            if not isinstance(data, list):
                raise ValueError(f"unexpected TfL response: {str(data)[:120]}")
            lines = []
            for line in data:
                if not isinstance(line, dict):
                    continue
                statuses = [s for s in line.get("lineStatuses") or [] if isinstance(s, dict)]
                worst = min(statuses, key=lambda s: _int(s.get("statusSeverity"), 10), default={})
                lines.append((clean(line.get("name") or line.get("id") or "?"),
                              str(line.get("id") or ""),
                              _int(worst.get("statusSeverity"), 10),
                              clean(worst.get("statusSeverityDescription") or "Unknown")))
            if not lines:
                raise ValueError("TfL returned no lines")
            with self.lock:
                self.tfl = (time.time(), lines)
            return True
        except Exception as e:
            log.warning("TfL fetch failed: %s", _error_kind(e))
            return False

    def refresh_weather(self):
        url = (f"{WEATHER_API}/v1/forecast?latitude={WEATHER_LAT:.4f}&longitude={WEATHER_LON:.4f}"
               "&daily=weather_code,temperature_2m_max,temperature_2m_min,"
               "precipitation_probability_max&timezone=Europe%2FLondon&forecast_days=3")
        try:
            daily = json.loads(_http_get(url, limit=1 << 20))["daily"]
            days = {}
            for k, day in enumerate(daily["time"]):
                def val(key):
                    arr = daily.get(key) or []
                    v = arr[k] if k < len(arr) else None
                    return v if isinstance(v, (int, float)) and math.isfinite(v) else None
                tmax, tmin = val("temperature_2m_max"), val("temperature_2m_min")
                if tmax is None or tmin is None:
                    continue
                code = val("weather_code")
                rain = val("precipitation_probability_max")
                days[datetime.strptime(day, "%Y-%m-%d").date()] = (
                    None if code is None else int(code), tmax, tmin, rain)
            if not days:
                raise ValueError("no usable days in the forecast")
            with self.lock:
                self.weather = (time.time(), days)
            return True
        except Exception as e:
            log.warning("weather fetch failed: %s", _error_kind(e))
            return False

    def refresh_departures(self):
        ok = True
        for stop in DEPARTURE_STOPS:
            url = f"{TFL_API}/StopPoint/{stop}/Arrivals"
            if TFL_APP_KEY:
                url += f"?app_key={TFL_APP_KEY}"
            try:
                data = json.loads(_http_get(url, limit=5 << 20))
                if not isinstance(data, list):
                    raise ValueError(f"unexpected arrivals response: {str(data)[:120]}")
                deps, station = [], None
                for a in data:
                    if not isinstance(a, dict) or not a.get("expectedArrival"):
                        continue
                    if a.get("destinationNaptanId") and a.get("destinationNaptanId") == a.get("naptanId"):
                        continue                          # terminates here: not a departure
                    when = datetime.fromisoformat(str(a["expectedArrival"]).replace("Z", "+00:00"))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    station = station or a.get("stationName")
                    deps.append(dict(
                        when=when.astimezone(TZ),
                        line_id=str(a.get("lineId") or "").lower(),
                        line=clean(a.get("lineName") or a.get("lineId") or "?", 20),
                        platform=clean(a.get("platformName") or a.get("direction") or "", 60),
                        dest=place_name(a.get("destinationName") or a.get("towards") or "?"),
                        mode=str(a.get("modeName") or "")))
                deps.sort(key=lambda x: x["when"])
                with self.lock:
                    self.departures[stop] = (time.time(), place_name(station or stop), deps)
                    self.stop_lines.setdefault(stop, set()).update(
                        x["line_id"] for x in deps if x["line_id"])
            except Exception as e:
                ok = False
                log.warning("arrivals fetch failed for %s: %s", stop, _error_kind(e))
        return ok

    def refresh_stop_lines(self):
        """Which lines serve each stop. The arrivals alone can't say: a suspended line has no
        arrivals, and that is exactly when its status matters."""
        ok = True
        for stop in DEPARTURE_STOPS:
            url = f"{TFL_API}/StopPoint/{stop}"
            if TFL_APP_KEY:
                url += f"?app_key={TFL_APP_KEY}"
            try:
                data = json.loads(_http_get(url, limit=5 << 20))
                ids = {str(l["id"]).lower() for l in (data.get("lines") or [])
                       if isinstance(l, dict) and l.get("id")}
                if not ids:
                    raise ValueError("no lines listed")
                with self.lock:
                    self.stop_lines.setdefault(stop, set()).update(ids)
            except Exception as e:
                ok = False
                log.warning("line look-up failed for %s: %s", stop, _error_kind(e))
        return ok

    def recompute_items(self, now=None):
        """Expand all calendars once for the longest span a view needs, plus a day either side;
        requests filter this. The margin keeps the window covering requests until the next
        recompute."""
        now = now or datetime.now(TZ)
        lo, hi = now - timedelta(days=1), now + timedelta(days=max(ITEM_DAYS, OVERVIEW_DAYS) + 1)
        with self.lock:
            cals = [c for _, c in self.cals.values()]
        if not cals:
            return True
        items = expand(cals, lo, hi)
        with self.lock:
            self.items = (lo, hi, items)
        return True

    def calendar_stale(self):
        """True when a configured calendar has never loaded, or its copy is over CAL_STALE_AFTER
        old. (With nothing loaded at all, the body says "Calendar unavailable" instead.)"""
        now = time.time()
        with self.lock:
            return bool(self.cals) and any(
                u not in self.cals or now - self.cals[u][0] > CAL_STALE_AFTER for u in CAL_URLS)

    def health(self):
        now = time.time()
        with self.lock:
            return {
                "calendars": {_calendar_label(u): {"age_s": round(now - t)}
                              for u, (t, _) in self.cals.items()},
                "calendar_errors": {_calendar_label(u): e for u, e in self.cal_errors.items()},
                "calendars_configured": len(CAL_URLS),
                "tfl_age_s": round(now - self.tfl[0]) if self.tfl else None,
                "weather_age_s": round(now - self.weather[0]) if self.weather else None,
                "departures_age_s": {s: round(now - t) for s, (t, _, _) in self.departures.items()},
                "stop_lines": {s: sorted(ids) for s, ids in self.stop_lines.items()},
                "items_cached": len(self.items[2]) if self.items else None,
            }


STORE = Store()


def refresh_calendars_and_items():
    ok = STORE.refresh_calendars()
    STORE.recompute_items()
    return ok


SOURCES = [  # (name, function, interval s, enabled)
    ("calendars", refresh_calendars_and_items, CAL_REFRESH, bool(CAL_URLS)),
    ("events", STORE.recompute_items, 60, bool(CAL_URLS)),  # roll the window forward
    ("tfl-status", STORE.refresh_tfl, TFL_REFRESH, True),
    ("departures", STORE.refresh_departures, DEPARTURES_REFRESH, bool(DEPARTURE_STOPS)),
    ("stop-lines", STORE.refresh_stop_lines, STOP_LINES_REFRESH, bool(DEPARTURE_STOPS)),
    ("weather", STORE.refresh_weather, WEATHER_REFRESH, True),
]


def initial_fetch(timeout):
    """Fill every cache once, in parallel, waiting at most timeout s in total. Returns the
    names of the sources whose fetch failed or hasn't finished."""
    failed = set()

    def run(name, fn):
        try:
            if fn() is False:
                failed.add(name)
        except Exception as e:
            failed.add(name)
            log.error("%s refresh error: %s", name, _error_kind(e))

    threads = {name: threading.Thread(target=run, args=(name, fn), daemon=True, name=f"initial-{name}")
               for name, fn, _, enabled in SOURCES if enabled and name != "events"}
    for th in threads.values():
        th.start()
    deadline = time.monotonic() + timeout
    for th in threads.values():
        th.join(timeout=max(0.0, deadline - time.monotonic()))
    late = {name for name, th in threads.items() if th.is_alive()}
    if late:
        log.warning("initial fetch of %s still running after %.0f s; serving anyway",
                    ", ".join(sorted(late)), timeout)
    return failed - late


def retry_delay(interval, failures):
    """Seconds until a source's next fetch: its interval, or after failures RETRY_AFTER doubling
    each time (2, 4, 8 ... minutes), never longer than the interval."""
    if not failures:
        return interval
    return min(interval, RETRY_AFTER * 2 ** min(failures - 1, 10))


def start_refreshers(stop, failed=()):
    """One thread per source, so a slow upstream never delays the others. initial_fetch() has
    just filled the caches, so each waits before its first fetch: one interval, or the retry
    delay if its initial fetch failed."""
    def loop(name, fn, interval, failures):
        while not stop.wait(retry_delay(interval, failures)):
            try:
                failures = failures + 1 if fn() is False else 0
            except Exception as e:
                failures += 1
                log.error("%s refresh error: %s", name, _error_kind(e))
    threads = []
    for name, fn, interval, enabled in SOURCES:
        if enabled:
            th = threading.Thread(target=loop, args=(name, fn, interval, int(name in failed)),
                                  daemon=True, name=name)
            th.start()
            threads.append(th)
    return threads


class Hysteresis:
    """Rounding with memory. A displayed value only changes once the reading is at least 3/4 of
    a step away from it, so a reading that hovers on a rounding boundary (57 %, 58 %, 57 % ...
    rounding to 55, 60, 55) doesn't redraw the panel on every wake."""

    def __init__(self):
        self.lock = threading.Lock()
        self.shown = {}

    def __call__(self, key, v, step):
        if v is None:
            return None
        with self.lock:
            if len(self.shown) > 512:                 # unbounded keys (client addresses, dates)
                self.shown.clear()
            last = self.shown.get(key)
            if last is None or abs(v - last) >= 0.75 * step:
                last = self.shown[key] = round(v / step) * step + 0.0   # + 0.0: no "-0.0"
            return last


STEADY = Hysteresis()


def _int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# --- Recurrence expansion (icalendar + dateutil) ----------------------------------------------
# Occurrences are expanded on naive wall-clock times in the event's own timezone and only then
# localised, so a weekly 09:00 meeting stays at 09:00 across DST changes, and RRULE UNTIL
# (UTC in Google's feeds) is converted into that same wall-clock frame first.

def _naive(v, tz):
    """date/datetime -> naive wall-clock datetime in tz (dates -> midnight)."""
    if not isinstance(v, datetime):
        return datetime(v.year, v.month, v.day)
    if v.tzinfo is None:
        return v
    return v.astimezone(tz).replace(tzinfo=None)


def _localise(naive, tz):
    if hasattr(tz, "localize"):          # pytz, used by icalendar < 6
        return tz.localize(naive)
    return naive.replace(tzinfo=tz)


def _key(v):
    """Comparable identity for RECURRENCE-ID matching."""
    if isinstance(v, datetime) and v.tzinfo is not None:
        return v.astimezone(timezone.utc).replace(tzinfo=None)
    return _naive(v, None)


def _date_list(ev, name):
    prop = ev.get(name)
    if prop is None:
        return []
    return [d.dt for p in (prop if isinstance(prop, list) else [prop]) for d in p.dts]


def _event_occurrences(ev, lo, hi, skip):
    ds = ev["DTSTART"].dt
    all_day = not isinstance(ds, datetime)
    tz = ds.tzinfo if (not all_day and ds.tzinfo is not None) else TZ
    floating = all_day or ds.tzinfo is None

    if "DTEND" in ev:
        de = ev["DTEND"].dt
        # Mixed date/datetime (invalid but seen in the wild): compare as wall-clock times
        same = type(de) is type(ds) and (not isinstance(ds, datetime)
                                         or (ds.tzinfo is None) == (de.tzinfo is None))
        dur = de - ds if same else _naive(de, tz) - _naive(ds, tz)
    elif "DURATION" in ev:
        dur = ev["DURATION"].dt
    else:
        dur = timedelta(days=1) if all_day else timedelta(0)
    if dur < timedelta(0):
        dur = timedelta(0)

    start_n = _naive(ds, tz)
    starts = {start_n}
    if "RRULE" in ev and "RECURRENCE-ID" not in ev:
        rule = icalendar.vRecur(dict(ev["RRULE"]))
        if "UNTIL" in rule:
            untils = []
            for u in rule["UNTIL"]:
                if not isinstance(u, datetime) and not all_day:
                    u = datetime(u.year, u.month, u.day, 23, 59, 59)   # DATE UNTIL: whole day
                untils.append(_naive(u, tz))
            rule["UNTIL"] = untils
        rr = rrulestr(rule.to_ical().decode(), dtstart=start_n)
        win_lo = _naive(lo, tz) - dur - timedelta(days=1)
        win_hi = _naive(hi, tz) + timedelta(days=1)
        starts = set(rr.between(win_lo, win_hi, inc=True))
    starts |= {_naive(d, tz) for d in _date_list(ev, "RDATE")}
    starts -= {_naive(d, tz) for d in _date_list(ev, "EXDATE")}

    for n in starts:
        start = _localise(n, tz)
        if (n if floating else _key(start)) in skip:
            continue
        if all_day:
            end = _localise(n + dur, tz)
        else:
            end = (start.astimezone(timezone.utc) + dur).astimezone(TZ)
        start = start.astimezone(TZ)
        if (end > lo and start < hi) or (end == start and lo <= start < hi):
            yield all_day, start, end


def occurrences(cal, lo, hi):
    """Yield (all_day, start, end, vevent) for every instance overlapping [lo, hi).

    Handles RRULE (incl. COUNT/UNTIL), RDATE, EXDATE and modified instances (RECURRENCE-ID).
    start/end are aware datetimes in TZ; all-day events start at local midnight. An event that
    can't be interpreted is logged and skipped rather than failing the whole calendar.
    """
    overridden = {}
    for ev in cal.walk("VEVENT"):
        try:
            if "RECURRENCE-ID" in ev:
                overridden.setdefault(str(ev.get("UID")), set()).add(_key(ev["RECURRENCE-ID"].dt))
        except Exception as e:
            log.warning("bad RECURRENCE-ID: %s", _error_kind(e))

    for ev in cal.walk("VEVENT"):
        if "DTSTART" not in ev:
            continue
        skip = overridden.get(str(ev.get("UID")), set()) if "RECURRENCE-ID" not in ev else set()
        try:
            for all_day, start, end in _event_occurrences(ev, lo, hi, skip):
                yield all_day, start, end, ev
        except Exception as e:
            log.warning("skipping invalid event: %s", _error_kind(e))


def clean(s, limit=200):
    """One line of drawable text: no control characters, newlines or emoji the font lacks."""
    zero_width = {0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF}
    s = "".join(ch for ch in str(s)
                if (ord(ch) >= 32 or ch in "\t\n\r") and ord(ch) < 0x1F000
                and not 0xFE00 <= ord(ch) <= 0xFE0F and ord(ch) not in zero_width)
    return " ".join(s.split())[:limit]


_STATION_SUFFIX = re.compile(
    r"\s+(?:\((?:[^)]*)\)\s*)?(?:Underground|Rail|DLR|Overground|Elizabeth line|Tram|Bus)\s+Station$"
    r"|\s+\([^)]*[Ll]ine\)$|\s+Station$")


def place_name(s):
    """"Morden Underground Station" -> "Morden", "Check Front of Train" -> "Check train"."""
    s = clean(s, 80)
    if s.lower().startswith("check front"):
        return "Check train"
    return _STATION_SUFFIX.sub("", s, count=1).strip() or s


def expand(cals, lo, hi):
    """All non-cancelled occurrences across calendars, de-duplicated, soonest first."""
    seen, items = set(), []
    for cal in cals:
        for all_day, start, end, ev in occurrences(cal, lo, hi):
            if str(ev.get("STATUS", "")).upper() == "CANCELLED":
                continue
            title = clean(ev.get("SUMMARY", "")) or "(no title)"
            key = (all_day, start, end, title)       # same event shared into two calendars
            if key in seen:
                continue
            seen.add(key)
            items.append(dict(all_day=all_day, start=start, end=end, title=title))
    items.sort(key=lambda i: (i["start"], not i["all_day"]))
    return items


def get_items(now, days):
    """Ongoing and upcoming events over [now, now + days), soonest first; None if no calendar
    has loaded yet. Served from the precomputed window when it covers the request."""
    hi = now + timedelta(days=days)
    if not CAL_URLS:                                  # placeholder until configured
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        demo = [(9, 30, "Design review"), (13, 0, "Team lunch"), (16, 0, "Library"),
                (20, 0, "Movie night")]
        items = [dict(all_day=False, start=day.replace(hour=h, minute=m),
                      end=day.replace(hour=h, minute=m) + timedelta(hours=1), title=t)
                 for h, m, t in demo]
        return [i for i in items if i["end"] > now]
    with STORE.lock:
        cached = STORE.items
        cals = [c for _, c in STORE.cals.values()]
    if cached and cached[0] <= now and cached[1] >= hi:
        items = cached[2]
    elif cals:
        items = expand(cals, now, hi)                 # e.g. --render with a --now far away
    else:
        return None
    return [i for i in items if i["end"] > now and i["start"] < hi]


# --- Drawing ------------------------------------------------------------------------------------

def fit(d, text, font, width):
    """Truncate text with an ellipsis to fit width px."""
    if width <= 0:
        return ""
    if d.textlength(text, font=font) <= width:
        return text
    lo, hi = 0, len(text)                             # binary search the longest prefix
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if d.textlength(text[:mid].rstrip() + "…", font=font) <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "…"


def day_bounds(now, n):
    """[local midnight, next local midnight) of the day n days from today. Calendar arithmetic
    on the date, then localise: correct across DST changes (those days are 23 or 25 h)."""
    dday = now.date() + timedelta(days=n)
    lo = datetime(dday.year, dday.month, dday.day, tzinfo=TZ)
    nxt = dday + timedelta(days=1)
    return lo, datetime(nxt.year, nxt.month, nxt.day, tzinfo=TZ)


def day_items(items, now, n):
    """Events overlapping day n that haven't ended yet."""
    lo, hi = day_bounds(now, n)
    return [i for i in items if i["start"] < hi and i["end"] > lo and i["end"] > now]


def auto_choice(items, now):
    """What the auto view shows: ("day", n) for the agenda of day n (0 = today), or
    ("week", None) when nothing is scheduled today or in the next LOOKAHEAD_DAYS days."""
    for n in range(LOOKAHEAD_DAYS + 1):
        if day_items(items, now, n):
            return "day", n
    return "week", None


def agenda_rows(items, now, n=0):
    """[(label, title, timed)] for day n. Labels: HH:MM; "All day" for all-day events and for
    timed ones covering the whole day; "→HH:MM" for timed events that began earlier and end
    that day. All-day rows first, then by start time."""
    lo, hi = day_bounds(now, n)
    rows = []
    for i in day_items(items, now, n):
        if i["all_day"] or (i["start"] <= lo and i["end"] >= hi):
            label, whole = "All day", True
        elif i["start"] < lo:
            label, whole = "→" + i["end"].strftime("%H:%M"), False
        else:
            label, whole = i["start"].strftime("%H:%M"), False
        rows.append((not whole, i["start"], label, i["title"], not whole))
    rows.sort(key=lambda r: (r[0], r[1]))
    return [(label, title, timed) for _, _, label, title, timed in rows]


# Layout. The panel is 27.7 mm wide (7.2 px/mm): 18 px text has 1.8 mm capitals, 20 px 2.1 mm.
# Nothing is drawn below FS_SMALL. Text is dark on white; inverted bars are bold and reserved
# for warnings.
FS_HEADER = 22               # date and outdoor temperature
FS_HERO = (46, 40, 34, 28)   # the next event's time: the largest that fits the width
FS_TITLE = 24                # the next event's title, on up to two lines
FS_ROW = 20                  # every other row
FS_DEPARTURE = 20            # times on the departures screen; destinations are 20, or 18 if long
FS_SMALL = 18                # footer, "+N" counts, warning bars
BODY_TOP = 34                # below the header rule
BODY_BOTTOM = 168            # above the footer rule
ROW_PITCH = 24


def wrap(d, text, font, width, lines=2):
    """Break text into at most `lines` lines of width px; an over-long last line gets a "…"."""
    words, out, cur = text.split(), [], ""
    for k, word in enumerate(words):
        trial = f"{cur} {word}".strip()
        if not cur or d.textlength(trial, font=font) <= width:
            cur = trial
        elif len(out) == lines - 1:
            cur = " ".join([cur] + words[k:])         # everything left goes on the last line
            break
        else:
            out.append(cur)
            cur = word
    out.append(cur)
    return [fit(d, line, font, width) for line in out if line]


def draw_message(d, F, text):
    """A short notice centred in the body."""
    lines = wrap(d, text, F.cb(FS_HEADER), W - 16, lines=3)
    y = (BODY_TOP + BODY_BOTTOM) // 2 - len(lines) * 14
    for line in lines:
        d.text((W // 2, y), line, font=F.cb(FS_HEADER), fill=0, anchor="ma")
        y += 28


def draw_bar(d, F, text, y, h):
    """Inverted warning bar."""
    f = F.cb(FS_SMALL)
    d.rectangle((0, y, W - 1, y + h - 1), fill=0)
    d.text((4, y + (h - 22) // 2), fit(d, text, f, W - 8), font=f, fill=1)


def draw_title(d, F, title, y):
    """An event title in bold on up to two lines. Returns the y below it."""
    for line in wrap(d, title, F.cb(FS_TITLE), W - 8):
        d.text((4, y), line, font=F.cb(FS_TITLE), fill=0)
        y += FS_TITLE + 3
    return y + 3


def draw_hero(d, F, label, title):
    """Today's next event: its time as large as fits, then the title. Returns the y below it."""
    f = next((F.b(s) for s in FS_HERO if d.textlength(label, font=F.b(s)) <= W - 8), F.b(FS_HERO[-1]))
    y = BODY_TOP - 2
    d.text((4, y), label, font=f, fill=0)
    return draw_title(d, F, title, y + f.getbbox(label)[3] + 2)


def draw_day_heading(d, F, when, label, title, timed):
    """A later day's first event, or today's when it lasts all day: "Tomorrow   09:30", then the
    title. Returns the y below it."""
    d.text((4, BODY_TOP), when, font=F.c(FS_TITLE), fill=0)
    if timed:
        d.text((W - 4, BODY_TOP), label, font=F.cb(FS_TITLE), fill=0, anchor="ra")
    else:
        d.text((W - 4, BODY_TOP + 3), "all day", font=F.c(FS_ROW), fill=0, anchor="ra")
    return draw_title(d, F, title, BODY_TOP + FS_TITLE + 5)


def draw_event_row(d, F, label, title, y, more=0):
    """"16:00 Library". more > 0 adds "+N" at the right for events that didn't fit."""
    right = W - 4
    if more:
        txt = f"+{more}"
        d.text((right, y + 2), txt, font=F.cb(FS_SMALL), fill=0, anchor="ra")
        right -= d.textlength(txt, font=F.cb(FS_SMALL)) + 6
    f = F.cb(FS_ROW)
    d.text((4, y), label, font=f, fill=0)
    x = 4 + max(d.textlength(label, font=f), d.textlength("00:00", font=f)) + 8
    d.text((x, y), fit(d, title, F.c(FS_ROW), right - x), font=F.c(FS_ROW), fill=0)


def draw_day_row(d, F, now, n, events, y, with_date):
    """One row for a day: weekday (and day of the month), its first event, and "+N" for more."""
    day_lo, _ = day_bounds(now, n)
    f = F.cb(FS_ROW)
    d.text((4, y), day_lo.strftime("%a"), font=f, fill=0)
    x = 4 + d.textlength("Wed", font=f)               # the widest weekday, so titles line up
    if with_date:
        x += 4 + d.textlength("00", font=F.c(FS_ROW))
        d.text((x, y), str(day_lo.day), font=F.c(FS_ROW), fill=0, anchor="ra")
    x += 5 if with_date else 8
    right = W - 2
    if len(events) > 1:
        more = f"+{len(events) - 1}"
        d.text((right, y + 2), more, font=F.cb(FS_SMALL), fill=0, anchor="ra")
        right -= d.textlength(more, font=F.cb(FS_SMALL)) + 6
    d.text((x, y), fit(d, events[0]["title"], F.c(FS_ROW), right - x), font=F.c(FS_ROW), fill=0)


def by_day_order(events):
    """All-day events first, then by start time."""
    return sorted(events, key=lambda i: (not i["all_day"], i["start"]))


def overview_days(items, now, limit=6):
    """[(n, events)] for the next `limit` days on which something starts, within OVERVIEW_DAYS.
    Today also counts what is still running. An event lasting several days is listed on its
    first day only, so a week's leave takes one row, not seven."""
    out = []
    for n in range(OVERVIEW_DAYS):
        lo, _ = day_bounds(now, n)
        events = [i for i in day_items(items, now, n) if n == 0 or i["start"] >= lo]
        if events:
            out.append((n, by_day_order(events)))
            if len(out) == limit:
                break
    return out


def draw_week(d, F, items, now):
    """The overview: one row per day that has events."""
    days = overview_days(items, now)
    if not days:
        draw_message(d, F, f"Nothing in the next {OVERVIEW_DAYS // 7} weeks")
    for k, (n, events) in enumerate(days):
        draw_day_row(d, F, now, n, events, BODY_TOP + 1 + k * 22, with_date=True)


# --- Departures -------------------------------------------------------------------------------

def wanted_direction(x):
    """False only when the platform names a direction other than DEPARTURE_DIRECTION. Platforms
    that name none (a terminus, a bus stop) are kept rather than hidden."""
    if not DEPARTURE_DIRECTION:
        return True
    platform = x["platform"].lower()
    return DEPARTURE_DIRECTION in platform or not any(c in platform for c in COMPASS)


def departure_rows(now, deps):
    """Up to DEPARTURES_PER_PLATFORM per platform, soonest first, beyond walking distance and
    in the wanted direction."""
    cut = now + timedelta(minutes=WALK_MINUTES)
    per, rows = {}, []
    for stop, (_, _, lst) in deps.items():
        for x in lst:
            key = (stop, x["line_id"], x["platform"])
            if x["when"] >= cut and wanted_direction(x) and per.get(key, 0) < DEPARTURES_PER_PLATFORM:
                per[key] = per.get(key, 0) + 1
                rows.append(x)
    rows.sort(key=lambda x: x["when"])
    return rows


SHORT_PLACES = {"Harrow & Wealdstone": "Harrow", "Stonebridge Park": "Stonebridge",
                "Battersea Power Station": "Battersea", "Golders Green": "Golders Grn"}


def short_place(name):
    """A shorter form of a destination, for when the full name doesn't fit."""
    if name in SHORT_PLACES:
        return SHORT_PLACES[name]
    for a, b in ((" Park", " Pk"), (" Road", " Rd"), (" Street", " St"), (" Junction", " Jn"),
                 (" Central", " Ctl")):
        name = name.replace(a, b)
    for a, b in ((" East", " E"), (" West", " W"), (" North", " N"), (" South", " S")):
        if name.endswith(a):
            name = name[:-len(a)] + b
    return name


def _badge(d, F, x, size):
    """(text, font, left, width) of a departure row's line badge."""
    badge = LINE_BADGES.get(x["line_id"], x["line"][:3])
    bf = F.b(FS_SMALL) if len(badge) == 1 else F.cb(FS_SMALL)
    bx = 4 + int(d.textlength("00:00", font=F.cb(size))) + 4
    return badge, bf, bx, max(size, int(d.textlength(badge, font=bf)) + 6)


def departure_style(d, F, rows, size):
    """(font, abbreviate) for the destinations in rows, the same for every row: the largest
    size from `size` down to FS_SMALL at which all names fit, in full or else abbreviated.
    If none does, FS_SMALL abbreviated, and names that are still too long get a "…"."""
    def fits(f, abbreviate):
        for x in rows:
            _, _, bx, bw = _badge(d, F, x, size)
            name = short_place(x["dest"]) if abbreviate else x["dest"]
            if d.textlength(name, font=f) > W - 2 - (bx + bw + 4):
                return False
        return True
    for s in sorted({s for s in (size, FS_ROW, FS_SMALL) if s <= size}, reverse=True):
        for abbreviate in (False, True):
            if fits(F.c(s), abbreviate):
                return F.c(s), abbreviate
    return F.c(FS_SMALL), True


def draw_departure_row(d, F, x, y, size, style):
    """"13:42 [J] Stratford": time, line badge, destination (on the time's baseline)."""
    f = F.cb(size)
    d.text((4, y), x["when"].strftime("%H:%M"), font=f, fill=0)
    badge, bf, bx, bw = _badge(d, F, x, size)
    d.rectangle((bx, y + 1, bx + bw - 1, y + size + 2), fill=0)
    d.text((bx + bw / 2, y + 2 + (size - 22) // 2), badge, font=bf, fill=1, anchor="ma")
    df, abbreviate = style
    x0 = bx + bw + 4
    name = short_place(x["dest"]) if abbreviate else x["dest"]
    d.text((x0, y + f.getmetrics()[0]), fit(d, name, df, W - 2 - x0), font=df, fill=0, anchor="ls")


def line_status():
    """Status of the lines you use: those serving DEPARTURE_STOPS, plus TFL_LINES.
    None when there is no status newer than TFL_STALE_AFTER. Otherwise (problems, closed):
    problems as (name, id, severity, description), worst first; closed is True when one of the
    lines isn't running, as overnight."""
    with STORE.lock:
        tfl = STORE.tfl
        local = set(TFL_LINES).union(*STORE.stop_lines.values())
    if tfl is None or time.time() - tfl[0] > TFL_STALE_AFTER:
        return None
    mine = [l for l in tfl[1] if l[1].lower() in local or l[0].lower() in local]
    problems = sorted((l for l in mine if l[2] not in TFL_STATUS_OK | TFL_STATUS_CLOSED),
                      key=lambda l: (l[2], l[0]))
    return problems, any(l[2] in TFL_STATUS_CLOSED for l in mine)


def draw_disruption_bar(d, F, mine, y, h):
    """Inverted bar for the worst disruption: "Northern: Minor Delays +1" (+N = further lines).
    When that is too wide, the line's badge stands in for its name, as on the departures rows."""
    name, line_id, _, desc = mine[0]
    more = f" +{len(mine) - 1}" if len(mine) > 1 else ""
    f = F.cb(FS_SMALL)
    d.rectangle((0, y, W - 1, y + h - 1), fill=0)
    ty = y + (h - 22) // 2
    for text in (f"{name}: {desc}{more}", f"{name}: {desc}"):
        if d.textlength(text, font=f) <= W - 8:
            d.text((4, ty), text, font=f, fill=1)
            return
    x, text = 4, f"{name}: {desc}"
    badge = LINE_BADGES.get(line_id.lower())
    if badge:
        bf = F.b(FS_SMALL) if len(badge) == 1 else f
        bw = max(20, int(d.textlength(badge, font=bf)) + 8)
        d.rectangle((x, ty + 1, x + bw - 1, ty + 20), fill=1)
        d.text((x + bw / 2, ty + 1), badge, font=bf, fill=0, anchor="ma")
        x, text = x + bw + 6, desc + more
    d.text((x, ty), fit(d, text, f, W - 4 - x), font=f, fill=1)


def draw_departures(d, F, now, low_battery):
    """Next departures from DEPARTURE_STOPS (clock times, so they stay right while the panel
    sleeps). Bottom line: a problem on your lines, else the battery warning, else the age of
    stale times, else the line status in two words."""
    with STORE.lock:
        deps = dict(STORE.departures)
    rows = departure_rows(now, deps)
    if not deps:
        draw_message(d, F, "Departures unavailable")
    elif not rows:
        draw_message(d, F, "No departures listed")
    style = departure_style(d, F, rows[:4], FS_DEPARTURE)
    for k, x in enumerate(rows[:4]):
        draw_departure_row(d, F, x, BODY_TOP + 1 + k * 33, FS_DEPARTURE, style)

    status = line_status()
    oldest = min((t for t, _, _ in deps.values()), default=None)
    if status and status[0]:
        draw_disruption_bar(d, F, status[0], 170, 30)
    elif low_battery:
        draw_bar(d, F, "Battery low", 170, 30)
    else:
        d.line((0, 170, W - 1, 170), fill=0, width=2)
        if oldest and time.time() - oldest > DEPARTURES_STALE_AFTER:
            text = datetime.fromtimestamp(oldest, TZ).strftime("Times as of %H:%M")
        elif status is None:
            text = "No line status"
        else:
            text = "Service closed" if status[1] else "Good service"
        d.text((W // 2, 174), text, font=F.cb(FS_ROW), fill=0, anchor="ma")


# --- The rows under the next event in the auto view ---------------------------------------------

def _parse_commute(spec):
    """"Mon-Fri 08:00-09:00" -> (weekdays set, start minute, end minute); "" -> None."""
    spec = spec.strip()
    if not spec:
        return None
    names = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    days, _, hours = spec.rpartition(" ")
    try:
        h0, h1 = (int(t[:2]) * 60 + int(t[3:5]) for t in hours.split("-"))
        if not days:
            wd = set(range(7))
        elif "-" in days:
            a, b = (names.index(x.strip().lower()[:3]) for x in days.split("-"))
            wd = {k % 7 for k in range(a, a + (b - a) % 7 + 1)}
        else:
            wd = {names.index(x.strip().lower()[:3]) for x in days.split(",")}
        return wd, h0, h1
    except (ValueError, IndexError):
        log.warning("ignoring invalid COMMUTE_WINDOW (expected e.g. 'Mon-Fri 08:00-09:00')")
        return None


COMMUTE = _parse_commute(os.environ.get("COMMUTE_WINDOW", ""))


def in_commute(now):
    if COMMUTE is None:
        return False
    wd, h0, h1 = COMMUTE
    m = now.hour * 60 + now.minute
    return now.weekday() in wd and h0 <= m < h1


def draw_slots(d, F, items, now, y, day_rows, after_day):
    """Fill [y, BODY_BOTTOM] with rows, in order: the day's other events ("+N" on the last if
    they don't all fit), a disruption on your lines (outside COMMUTE_WINDOW; inside it the
    footer carries it), departures (inside COMMUTE_WINDOW only, as they change on every wake),
    then the following days that have events."""
    cap = (BODY_BOTTOM + 2 - y) // ROW_PITCH
    if cap <= 0:
        return
    with STORE.lock:
        deps = dict(STORE.departures)
    commute = in_commute(now)
    slots = [("event", r) for r in day_rows]
    status = line_status()
    if status and status[0] and not commute:
        slots.append(("disruption", status[0]))
    if commute:
        slots += [("departure", x) for x in departure_rows(now, deps)[:2]]
    slots += [("day", n) for n in range(after_day + 1, after_day + 1 + LOOKAHEAD_DAYS)
              if day_items(items, now, n)]
    hidden = max(0, len(day_rows) - cap)
    style = departure_style(d, F, [x for kind, x in slots[:cap] if kind == "departure"], FS_ROW)
    for k, (kind, x) in enumerate(slots[:cap]):
        if kind == "event":
            draw_event_row(d, F, x[0], x[1], y, more=hidden if k == cap - 1 else 0)
        elif kind == "disruption":
            draw_disruption_bar(d, F, x, y, ROW_PITCH)
        elif kind == "departure":
            draw_departure_row(d, F, x, y, FS_ROW, style)
        else:                                         # a weekday repeats after 6 days: add the date
            draw_day_row(d, F, now, x, by_day_order(day_items(items, now, x)), y, with_date=x > 6)
        y += ROW_PITCH


# --- Weather --------------------------------------------------------------------------------------

def weather_kind(code):
    """WMO weather code -> icon."""
    if code is None:
        return None
    if code <= 1:
        return "sun"
    if code == 2:
        return "partly"
    if code == 3:
        return "cloud"
    if code in (45, 48):
        return "fog"
    if 51 <= code <= 57:
        return "drizzle"
    if 71 <= code <= 77 or code in (85, 86):
        return "snow"
    if code >= 95:
        return "storm"
    return "rain"                                    # 61-67, 80-82


def _cloud(d, x, y, ink, border=None):
    """Cloud in a 24x14 box at x, y. border: draw it 1 px larger in that colour first."""
    parts = [("e", (x, y + 5, x + 11, y + 14)), ("e", (x + 5, y, x + 18, y + 12)),
             ("e", (x + 12, y + 4, x + 24, y + 14)), ("r", (x + 5, y + 8, x + 19, y + 14))]
    passes = ((border, 1), (ink, 0)) if border is not None else ((ink, 0),)
    for colour, grow in passes:
        for kind, (a, b, c, e) in parts:
            box = (a - grow, b - grow, c + grow, e + grow)
            (d.ellipse if kind == "e" else d.rectangle)(box, fill=colour)


def draw_weather_icon(d, x, y, kind, ink=1):
    """28x28 icon; ink is the foreground (1 = white on the black header)."""
    bg = 1 - ink
    if kind == "sun":
        cx, cy = x + 14, y + 14
        d.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), fill=ink)
        for k in range(8):
            a = k * math.pi / 4
            d.line((cx + 9 * math.cos(a), cy + 9 * math.sin(a),
                    cx + 12 * math.cos(a), cy + 12 * math.sin(a)), fill=ink, width=2)
    elif kind == "partly":
        cx, cy = x + 10, y + 9
        d.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=ink)
        for k in range(8):
            a = k * math.pi / 4
            d.line((cx + 7 * math.cos(a), cy + 7 * math.sin(a),
                    cx + 9 * math.cos(a), cy + 9 * math.sin(a)), fill=ink, width=1)
        _cloud(d, x + 4, y + 12, ink, border=bg)
    elif kind == "fog":
        for k, (a, b) in enumerate(((3, 23), (6, 26), (2, 20), (7, 25))):
            d.line((x + a, y + 7 + 5 * k, x + b, y + 7 + 5 * k), fill=ink, width=2)
    else:
        _cloud(d, x + 2, y + (9 if kind == "cloud" else 3), ink)
        if kind == "rain":
            for k in range(3):
                d.line((x + 9 + 6 * k, y + 20, x + 6 + 6 * k, y + 27), fill=ink, width=2)
        elif kind == "drizzle":
            for k in range(3):
                d.ellipse((x + 7 + 6 * k, y + 21, x + 9 + 6 * k, y + 23), fill=ink)
        elif kind == "snow":
            for k in range(3):
                cx, cy = x + 8 + 6 * k, y + 23 + (k % 2) * 2
                d.line((cx - 2, cy, cx + 2, cy), fill=ink)
                d.line((cx, cy - 2, cx, cy + 2), fill=ink)
        elif kind == "storm":
            d.polygon([(x + 15, y + 17), (x + 10, y + 24), (x + 14, y + 24), (x + 11, y + 28),
                       (x + 19, y + 21), (x + 15, y + 21), (x + 18, y + 17)], fill=ink)


def forecast(now):
    """(label, kind, tmax, tmin, rain) for today (label None), or from WEATHER_EVENING_HOUR
    for tomorrow (label = its weekday);
    quantised so small forecast revisions don't redraw the panel. None if unavailable."""
    with STORE.lock:
        w = STORE.weather
    if w is None:
        return None
    tomorrow = now.hour >= WEATHER_EVENING_HOUR
    day = now.date() + timedelta(days=1 if tomorrow else 0)
    if day not in w[1]:
        return None
    code, tmax, tmin, rain = w[1][day]
    rain = None if rain is None else int(round(rain / 10.0) * 10)
    tmax = int(STEADY(("tmax", day), tmax, 1))        # 11.4 / 11.6 revisions don't flip 11° / 12°
    return (day.strftime("%a") if tomorrow else None, weather_kind(code), tmax, round(tmin), rain)


def fnum(qs, key):
    """A finite query value inside its plausible range, else None."""
    try:
        v = float(qs.get(key, [""])[0])
    except (ValueError, OverflowError):
        return None
    lo, hi = SANE[key]
    return v if math.isfinite(v) and lo <= v <= hi else None


def quant(v, step):
    return None if v is None else round(v / step) * step + 0.0   # + 0.0: no "-0.0"


def battery_pct(volts):
    if volts is None:
        return None
    if volts <= LIPO_CURVE[0][0]:
        return 0
    for (v0, p0), (v1, p1) in zip(LIPO_CURVE, LIPO_CURVE[1:]):
        if volts <= v1:
            return p0 + (p1 - p0) * (volts - v0) / (v1 - v0)
    return 100


def draw_battery(d, x, y, pct, ink=0):
    """20x11 px outline with 0-4 bars (bucketed so small drops don't redraw)."""
    d.rectangle((x, y, x + 19, y + 10), outline=ink)
    d.rectangle((x + 20, y + 3, x + 21, y + 7), fill=ink)
    if pct is None:
        d.line((x + 3, y + 3, x + 16, y + 7), fill=ink)
        return
    for k in range(min(4, round(pct / 25))):
        d.rectangle((x + 2 + k * 4, y + 2, x + 4 + k * 4, y + 8), fill=ink)


def draw_header(d, F, now):
    """One line: weekday and date, then the outdoor forecast as an icon and the day's high.
    No clock: the panel only refreshes when the bitmap changes, so a clock would force a
    refresh on every wake and still be up to 15 minutes stale."""
    right = W - 4
    label = None
    fc = forecast(now)
    if fc is not None:
        label, kind, tmax = fc[0], fc[1], fc[2]
        temp = f"{tmax}°"
        d.text((right, 2), temp, font=F.cb(FS_HEADER), fill=0, anchor="ra")
        right -= d.textlength(temp, font=F.cb(FS_HEADER)) + 4
        if kind:
            draw_weather_icon(d, right - 28, 0, kind, ink=0)
            right -= 32
    date = now.strftime("%a %-d")
    f = F.cb(FS_HEADER)
    if label:                                         # evening: "Sun" marks tomorrow's forecast
        need = d.textlength(label, font=F.c(FS_SMALL)) + 6
        if 4 + d.textlength(date, font=f) + need > right:
            f = F.cb(FS_ROW)                          # make room with a slightly smaller date
        if 4 + d.textlength(date, font=f) + need <= right:
            d.text((right, 5), label, font=F.c(FS_SMALL), fill=0, anchor="ra")
    d.text((4, 2 if f is F.cb(FS_HEADER) else 4), date, font=f, fill=0)
    d.line((0, 30, W - 1, 30), fill=0, width=2)


def draw_footer(d, F, now, t, rh, bat, calendar_stale):
    """Bottom line of the calendar views, by priority: a disruption on your lines during
    COMMUTE_WINDOW, the battery warning, stale calendar data, else the room readings."""
    status = line_status()
    if status and status[0] and in_commute(now):
        draw_disruption_bar(d, F, status[0], 170, 30)
    elif bat is not None and bat < LOW_BATTERY_V:
        draw_bar(d, F, "Battery low", 170, 30)
        draw_battery(d, W - 28, 179, battery_pct(bat), ink=1)
    else:
        d.line((0, 170, W - 1, 170), fill=0, width=2)
        room = ("--°" if t is None else f"{t:.1f}°") + " · " + ("--%" if rh is None else f"{rh:.0f}%")
        d.text((6, 175), "Calendar offline" if calendar_stale else "Room " + room,
               font=F.c(FS_SMALL), fill=0)
        draw_battery(d, W - 28, 179, battery_pct(bat))


_render_lock = threading.Lock()   # FreeType faces aren't thread-safe; renders take ~20 ms


def render(t, rh, bat, fonts, now=None, view="auto"):
    F = fonts
    now = now or datetime.now(TZ)
    img = Image.new("1", (W, H), 1)       # 1 = white paper, 0 = black ink
    d = ImageDraw.Draw(img)
    with _render_lock:
        draw_header(d, F, now)
        if view == "tfl":
            draw_departures(d, F, now, bat is not None and bat < LOW_BATTERY_V)
        else:
            items = get_items(now, OVERVIEW_DAYS if view == "week" else ITEM_DAYS)
            if items is None:
                draw_message(d, F, "Calendar unavailable")
            elif view == "week":
                draw_week(d, F, items, now)
            else:
                kind, n = auto_choice(items, now)
                if kind == "week":
                    draw_message(d, F, f"Nothing in the next {LOOKAHEAD_DAYS} days")
                else:
                    rows = agenda_rows(items, now, n)
                    first = next((r for r in rows if r[2]), rows[0])    # the next timed event
                    if n == 0 and first[2]:
                        y = draw_hero(d, F, first[0], first[1])
                    else:
                        when = ("Today", "Tomorrow")[n] if n < 2 else day_bounds(now, n)[0].strftime("%a %-d")
                        y = draw_day_heading(d, F, when, *first)
                    d.line((4, y, W - 5, y), fill=0)
                    draw_slots(d, F, items, now, y + 3, [r for r in rows if r is not first], n)
            draw_footer(d, F, now, t, rh, bat, STORE.calendar_stale())
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def render_error(msg, fonts=None):
    """Last resort when render() raised: still a valid 200x200 PNG, so the board shows something
    legible instead of counting a failure. Uses the normal fonts when they work, else Pillow's
    built-in one."""
    img = Image.new("1", (W, H), 1)
    d = ImageDraw.Draw(img)
    try:
        with _render_lock:
            d.text((4, 2), "Renderer error", font=fonts.cb(FS_HEADER), fill=0)
            d.line((0, 30, W - 1, 30), fill=0, width=2)
            for k, line in enumerate(wrap(d, clean(msg), fonts.c(FS_SMALL), W - 8, lines=7)):
                d.text((4, BODY_TOP + k * 22), line, font=fonts.c(FS_SMALL), fill=0)
    except Exception:
        img.paste(1, (0, 0, W, H))
        d.text((8, 8), "Renderer error", fill=0)
        for k, line in enumerate([msg[i:i + 30] for i in range(0, min(len(msg), 270), 30)]):
            d.text((8, 28 + 14 * k), line, fill=0)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class Fonts:
    """Cached size -> font loaders: b = DejaVu Sans Bold, cb / c = Condensed Bold / Condensed.
    The condensed faces fit about 10 % more characters per line at the same height."""

    def __init__(self, directory):
        def loader(name):
            path = os.path.join(directory, name)
            return functools.lru_cache(maxsize=None)(lambda size: ImageFont.truetype(path, size))

        self.b = loader("DejaVuSans-Bold.ttf")
        if all(os.path.isfile(os.path.join(directory, n))
               for n in ("DejaVuSansCondensed-Bold.ttf", "DejaVuSansCondensed.ttf")):
            self.cb, self.c = loader("DejaVuSansCondensed-Bold.ttf"), loader("DejaVuSansCondensed.ttf")
        else:
            log.warning("DejaVu Sans Condensed not found in %s; using the wider regular faces", directory)
            self.cb, self.c = self.b, loader("DejaVuSans.ttf")
        self.b(FS_ROW), self.cb(FS_ROW), self.c(FS_ROW)   # load now, not on the first request


def load_fonts(font_dir):
    """Fonts from --font-dir or the usual system locations; fails fast if DejaVu isn't found."""
    for cand in ([font_dir] if font_dir else []) + FONT_DIRS:
        if all(os.path.isfile(os.path.join(cand, n)) for n in ("DejaVuSans-Bold.ttf", "DejaVuSans.ttf")):
            return Fonts(cand)
    sys.exit("DejaVu Sans not found; install dejavu-sans-fonts or pass --font-dir")


# --- HTTP ---------------------------------------------------------------------------------------

def make_handler(fonts, api_key=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "epaper-renderer/1"
        timeout = 10                                  # drop connections that send nothing

        def _send(self, code, ctype, body, head=False):
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if code == 401:
                    self.send_header("WWW-Authenticate", 'Bearer realm="epaper"')
                self.end_headers()
                if not head:
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass                                  # the board gave up; nothing to do

        def _authorized(self):
            if api_key is None:
                return True
            values = self.headers.get_all("Authorization", [])
            if len(values) != 1:
                return False
            scheme, _, token = values[0].partition(" ")
            return (scheme.lower() == "bearer" and token.isascii()
                    and hmac.compare_digest(token, api_key))

        def _handle(self, head=False):
            if not self._authorized():
                self._send(401, "text/plain", b"unauthorized\n", head)
                return
            url = urlparse(self.path)
            if url.path == "/healthz":
                self._send(200, "application/json", json.dumps(STORE.health()).encode(), head)
                return
            if url.path != "/dashboard_200x200.png":
                self._send(404, "text/plain", b"not found\n", head)
                return
            qs = parse_qs(url.query)
            view = qs.get("view", ["auto"])[0]
            who = self.client_address[0]              # one board per address
            try:
                png = render(STEADY((who, "t"), fnum(qs, "t"), QUANT_TEMP),
                             STEADY((who, "rh"), fnum(qs, "rh"), QUANT_RH),
                             STEADY((who, "bat"), fnum(qs, "bat"), QUANT_BATTERY),
                             fonts, view=view if view in VIEWS else "auto")
            except Exception as e:
                log.error("render failed: %s", _error_kind(e))
                png = render_error(_error_kind(e), fonts)
            self._send(200, "image/png", png, head)

        def do_GET(self):
            self._handle()

        def do_HEAD(self):
            self._handle(head=True)

        def log_message(self, fmt, *args):
            # Never log raw requests, including credentials accidentally put in URLs.
            pass

    return Handler


def make_server(address, fonts):
    key = os.environ.get("RENDERER_API_KEY")
    if key is not None and not re.fullmatch(r"[A-Za-z0-9._~+/-]{32,}=*", key):
        raise ValueError("Invalid RENDERER_API_KEY. Generate a new key with: openssl rand -hex 32")

    server = ThreadingHTTPServer(address, make_handler(fonts, key))
    if key is None:
        # Check the actual bound IP, including when --bind was a hostname.
        ip = ipaddress.ip_address(server.server_address[0])
        if ip.is_unspecified or not ip.is_private:
            server.server_close()
            raise ValueError("Set RENDERER_API_KEY before binding to a wildcard or public address")
        log.warning("No RENDERER_API_KEY: anyone who can reach this server can read the dashboard")
    return server


# --- CLI ----------------------------------------------------------------------------------------

def dump(now, days):
    """--dump: fetch each source fresh and print what was found."""
    print(f"now: {now:%a %d %b %Y %H:%M %Z}   window: {days} days")
    if not CAL_URLS:
        print("CALENDAR_ICS_URL is not set (or empty) in this process's environment:"
              " the server shows placeholder events.")
    for n, url in enumerate(CAL_URLS, 1):
        print(f"\nCalendar {n}")
        try:
            body = _http_get(url)
            print(f"  fetched {len(body)} bytes")
        except Exception as e:
            print(f"  fetch failed: {_error_kind(e)}")
            continue
        if not body.lstrip().startswith(b"BEGIN:VCALENDAR"):
            print("  not an iCalendar file")
            print("  (use the 'Secret address in iCal format', not the public or embed link)")
            continue
        try:
            cal = icalendar.Calendar.from_ical(body)
        except Exception as e:
            print(f"  parse failed: {_error_kind(e)}")
            continue
        STORE.cals[url] = (time.time(), cal)
        vevents = list(cal.walk("VEVENT"))
        starts = [ev["DTSTART"].dt for ev in vevents if "DTSTART" in ev]
        as_date = [v.date() if isinstance(v, datetime) else v for v in starts]
        print(f"  calendar: {cal.get('X-WR-CALNAME', '?')}  tz: {cal.get('X-WR-TIMEZONE', '?')}")
        print(f"  VEVENTs: {len(vevents)} ({sum('RRULE' in ev for ev in vevents)} recurring,"
              f" {sum('RECURRENCE-ID' in ev for ev in vevents)} modified instances)")
        if as_date:
            print(f"  DTSTART range: {min(as_date)} .. {max(as_date)}")
        occ = sorted(occurrences(cal, now, now + timedelta(days=days)), key=lambda o: o[1])
        print(f"  occurrences in window: {len(occ)}")
        for all_day, start, end, ev in occ:
            when = f"{start:%a %d %b}  all day " if all_day else f"{start:%a %d %b %H:%M}-{end:%H:%M}"
            flags = [f for f, c in (("CANCELLED", str(ev.get("STATUS", "")).upper() == "CANCELLED"),
                                    ("ended", end <= now)) if c]
            print(f"    {when}  {clean(ev.get('SUMMARY', '(no title)'))}"
                  + (f"  [{', '.join(flags)}]" if flags else ""))
    items = get_items(now, ITEM_DAYS)
    if items is None:
        shown = "calendar unavailable"
    else:
        kind, n = auto_choice(items, now)
        shown = ("6-day overview (nothing scheduled)" if kind == "week" else
                 "today's agenda" if n == 0 else f"agenda for {day_bounds(now, n)[0]:%a %d %b}")
    print(f"\nrender (view=auto) would show: {shown}")

    print(f"\nTfL: {TFL_API}  lines: {','.join(TFL_LINES) or '(only disrupted)'}")
    STORE.refresh_tfl()
    if STORE.tfl is None:
        print("  unavailable (see warning above)")
    else:
        names = {r[0].lower() for r in STORE.tfl[1]} | {r[1].lower() for r in STORE.tfl[1]}
        for name, lid, sev, desc in STORE.tfl[1]:
            print(f"  {sev:>2}  {name:<20} {lid:<16} {desc}")
        for k in TFL_LINES:
            if k not in names:
                print(f"  TFL_LINES entry {k!r} matches no line id or name")

    print(f"\nDepartures (walk {WALK_MINUTES} min): {', '.join(DEPARTURE_STOPS) or '(none)'}")
    STORE.refresh_stop_lines()
    for stop in DEPARTURE_STOPS:
        print(f"  {stop} is served by: {', '.join(sorted(STORE.stop_lines.get(stop, []))) or 'unknown'}")
    STORE.refresh_departures()
    for stop in DEPARTURE_STOPS:
        if stop not in STORE.departures:
            print(f"  {stop}: unavailable (see warning above)")
            continue
        _, name, deps = STORE.departures[stop]
        print(f"  {stop} = {name}: {len(deps)} departures listed"
              f" (direction filter: {DEPARTURE_DIRECTION or 'off'})")
        for x in deps[:16]:
            print(f"    {x['when']:%H:%M}  {x['line']:<10} {x['platform'][:28]:<28} {x['dest']}"
                  + ("" if wanted_direction(x) else "  [hidden: direction]"))

    print(f"\nWeather: {WEATHER_LAT:.4f}, {WEATHER_LON:.4f}")
    STORE.refresh_weather()
    if STORE.weather is None:
        print("  unavailable (see warning above)")
    else:
        for day, (code, tmax, tmin, rain) in sorted(STORE.weather[1].items()):
            print(f"  {day:%a %d %b}  code {code} ({weather_kind(code)})  {tmax}°/{tmin}°  rain {rain}%")
        print(f"  header shows: {forecast(now)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=os.environ.get("RENDERER_PORT") or 8080)
    ap.add_argument("--bind", default=os.environ.get("RENDERER_BIND") or "127.0.0.1",
                    help="listen address (default: localhost; public/wildcard requires RENDERER_API_KEY)")
    ap.add_argument("--font-dir", help="directory with DejaVuSans.ttf and DejaVuSans-Bold.ttf")
    ap.add_argument("--dump", action="store_true", help="print diagnostics including private events and exit")
    ap.add_argument("--now", help="pretend it is this local time, e.g. 2026-11-02T08:00")
    ap.add_argument("--days", type=int, default=7, help="--dump window length")
    ap.add_argument("--render", metavar="FILE", help="write one PNG and exit (preview)")
    ap.add_argument("--view", choices=VIEWS, default="auto")
    ap.add_argument("--t", type=float, help="preview temperature")
    ap.add_argument("--rh", type=float, help="preview humidity")
    ap.add_argument("--bat", type=float, help="preview battery voltage")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    now = None
    if a.now:
        now = datetime.fromisoformat(a.now)
        now = now.replace(tzinfo=TZ) if now.tzinfo is None else now.astimezone(TZ)
    if a.dump:
        dump(now or datetime.now(TZ), a.days)
        return

    fonts = load_fonts(a.font_dir)
    if a.render:                                      # one-shot: fetch everything the server would
        initial_fetch(timeout=FETCH_TIMEOUT + 5)
        qs = {k: [str(v)] for k, v in (("t", a.t), ("rh", a.rh), ("bat", a.bat)) if v is not None}
        with open(a.render, "wb") as f:
            f.write(render(quant(fnum(qs, "t"), QUANT_TEMP), quant(fnum(qs, "rh"), QUANT_RH),
                           fnum(qs, "bat"), fonts, now=now, view=a.view))
        return

    # Listen first, so a request that arrives during start-up waits instead of being refused.
    # Then fill the caches, so the first response doesn't say "unavailable" -- but for no
    # longer than the board is willing to wait (its HTTP timeout is 8 s).
    try:
        server = make_server((a.bind, a.port), fonts)
    except ValueError as e:
        ap.error(str(e))
    with server:
        failed = initial_fetch(timeout=5)
        stop = threading.Event()
        start_refreshers(stop, failed)
        log.info("serving on %s:%d (%d calendar(s), TfL lines: %s)", a.bind, a.port, len(CAL_URLS),
                 ",".join(TFL_LINES) or "disrupted only")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()


if __name__ == "__main__":
    main()
