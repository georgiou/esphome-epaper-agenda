#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-only
"""Dashboard renderer for monochrome e-paper displays.

GET /dashboard_200x200.png?t=21.4&rh=48&bat=3.92&view=auto
  t     room temperature, °C
  rh    relative humidity, %
  bat   battery voltage, V
  view  auto  the next event today, large, then the rest of today; if nothing is left today,
              the next day with events within 6 days. Spare rows show the following days.
        week  overview: the next six days that have events, one row each, up to 4 weeks ahead
        tfl   next departures from nearby stations, with line status underneath
Optional X-Device-ID header: stable ESPHome name for sensor rounding behind a proxy.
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
Preview:  python3 renderer.py --render out.png [--layout 200x200] [--view tfl] [--now 2026-11-02T08:00]
Debug:    python3 renderer.py --dump [--now ...] [--days 7]  (prints private events)
The server speaks plain HTTP. Put it behind an HTTPS proxy for remote access.
"""
import argparse
import concurrent.futures
import functools
import hmac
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
from PIL import ImageFont

if __package__:
    from . import layouts
else:  # Direct execution by the launcher and container.
    import layouts

log = logging.getLogger("renderer")

TZ = ZoneInfo("Europe/London")
VIEWS = ("auto", "week", "tfl")

CAL_URLS = [u.strip() for u in os.environ.get("CALENDAR_ICS_URL", "").split(",") if u.strip()]
CAL_REFRESH = 300            # s between calendar fetches
CAL_STALE_AFTER = 3600       # s; older calendar data gets a marker in the header
ITEM_DAYS = 2 * layouts.common.LOOKAHEAD_DAYS + 1   # auto view and following days
OVERVIEW_DAYS = layouts.common.OVERVIEW_DAYS
CAL_MAX_BYTES = 20 << 20     # refuse absurdly large feeds instead of eating memory

TFL_API = os.environ.get("TFL_API", "https://api.tfl.gov.uk").rstrip("/")
TFL_APP_KEY = os.environ.get("TFL_APP_KEY", "")
TFL_MODES = "tube,elizabeth-line,overground,dlr"
TFL_LINES = [line.strip().lower() for line in os.environ.get("TFL_LINES", "").split(",") if line.strip()]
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
# Plausible sensor ranges; anything outside is treated as missing rather than drawn.
SANE = {"t": (-40.0, 85.0), "rh": (0.0, 100.0), "bat": (2.0, 5.0)}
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
                ids = {str(line["id"]).lower() for line in (data.get("lines") or [])
                       if isinstance(line, dict) and line.get("id")}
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
            if len(self.shown) > 512:                 # bound device IDs, legacy addresses and dates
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
    mine = [line for line in tfl[1] if line[1].lower() in local or line[0].lower() in local]
    problems = sorted((line for line in mine if line[2] not in TFL_STATUS_OK | TFL_STATUS_CLOSED),
                      key=lambda line: (line[2], line[0]))
    return problems, any(line[2] in TFL_STATUS_CLOSED for line in mine)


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


def render(t, rh, bat, fonts, now=None, view="auto", layout=layouts.DEFAULT):
    """Assemble a frame from the shared caches, independent of the target resolution."""
    now = now or datetime.now(TZ)
    with STORE.lock:
        deps = dict(STORE.departures)
    oldest = min((stamp for stamp, _, _ in deps.values()), default=None)
    stale_since = None
    if oldest is not None and time.time() - oldest > DEPARTURES_STALE_AFTER:
        stale_since = datetime.fromtimestamp(oldest, TZ)
    days = OVERVIEW_DAYS if view == "week" else ITEM_DAYS
    data = layouts.common.Dashboard(
        now=now, view=view, temperature=t, humidity=rh, battery=bat,
        items=get_items(now, days) if view != "tfl" else None,
        calendar_stale=STORE.calendar_stale(), forecast=forecast(now),
        departures=departure_rows(now, deps) if deps else None,
        stale_departures_since=stale_since, line_status=line_status(), commute=in_commute(now),
    )
    return layouts.render(layout, data, fonts)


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
        self.b(20), self.cb(20), self.c(20)   # load now, not on the first request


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
            match = re.fullmatch(r"/dashboard_([0-9]+x[0-9]+)\.png", url.path)
            if not match or match[1] not in layouts.BY_SIZE:
                self._send(404, "text/plain", b"not found\n", head)
                return
            size = match[1]
            # Node names are non-secret labels, not credentials. Older firmware sent no ID.
            ids = self.headers.get_all("X-Device-ID", [])
            if ids and (len(ids) != 1 or not re.fullmatch(r"[a-z0-9_-]{1,63}", ids[0])):
                self._send(400, "text/plain", b"invalid device id\n", head)
                return
            who = ("device", ids[0]) if ids else ("address", self.client_address[0])
            qs = parse_qs(url.query)
            view = qs.get("view", ["auto"])[0]
            try:
                png = render(STEADY((who, "t"), fnum(qs, "t"), QUANT_TEMP),
                             STEADY((who, "rh"), fnum(qs, "rh"), QUANT_RH),
                             STEADY((who, "bat"), fnum(qs, "bat"), QUANT_BATTERY),
                             fonts, view=view if view in VIEWS else "auto", layout=size)
            except Exception as e:
                log.error("render failed: %s", _error_kind(e))
                png = layouts.render_error(size, _error_kind(e), fonts)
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
        kind, n = layouts.common.auto_choice(items, now)
        shown = ("6-day overview (nothing scheduled)" if kind == "week" else
                 "today's agenda" if n == 0 else f"agenda for {layouts.common.day_bounds(now, n)[0]:%a %d %b}")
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
    ap.add_argument("--layout", choices=layouts.BY_SIZE, default=layouts.DEFAULT,
                    help="panel size for --render (default: %(default)s)")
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
                           fnum(qs, "bat"), fonts, now=now, view=a.view, layout=a.layout))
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
