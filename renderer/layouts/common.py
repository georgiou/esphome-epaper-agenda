# SPDX-License-Identifier: GPL-3.0-only
"""The data available to a layout, plus reusable calendar, text and icon helpers."""
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise

LOOKAHEAD_DAYS = 6           # auto view: how far ahead to look for the next day with events
OVERVIEW_DAYS = 28           # overview: how far ahead to look for days with events
LOW_BATTERY_V = 3.55         # below this the footer turns into a warning
# Rough Li-ion curve: (volts, percent). Good enough for a 4-bar gauge.
LIPO_CURVE = [(3.30, 0), (3.60, 10), (3.70, 30), (3.80, 50), (3.95, 75), (4.10, 95), (4.20, 100)]
LINE_BADGES = {"bakerloo": "B", "central": "C", "circle": "Ci", "district": "D", "dlr": "DLR",
               "elizabeth": "E", "hammersmith-city": "H", "jubilee": "J", "metropolitan": "M",
               "northern": "N", "piccadilly": "P", "victoria": "V", "waterloo-city": "W"}


@dataclass(frozen=True)
class Dashboard:
    """One request's readings and cached data. Layouts never fetch feeds or mutate the cache."""
    now: datetime
    view: str
    temperature: float | None
    humidity: float | None
    battery: float | None
    items: list[dict] | None  # None if unavailable or not needed for this view
    calendar_stale: bool
    forecast: tuple | None  # (day label, weather icon, high, low, rain %)
    departures: list[dict] | None  # None if unavailable, [] if no services
    stale_departures_since: datetime | None
    line_status: tuple | None  # (disruptions, closed)
    commute: bool


def day_bounds(now, n):
    """[local midnight, next local midnight) of the day n days from today. Calendar arithmetic
    on the date, then localise: correct across DST changes (those days are 23 or 25 h)."""
    dday = now.date() + timedelta(days=n)
    lo = datetime(dday.year, dday.month, dday.day, tzinfo=now.tzinfo)
    nxt = dday + timedelta(days=1)
    return lo, datetime(nxt.year, nxt.month, nxt.day, tzinfo=now.tzinfo)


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


def battery_pct(volts):
    if volts is None:
        return None
    if volts <= LIPO_CURVE[0][0]:
        return 0
    for (v0, p0), (v1, p1) in pairwise(LIPO_CURVE):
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
