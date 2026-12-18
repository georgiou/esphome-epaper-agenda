# SPDX-License-Identifier: GPL-3.0-only
"""Monochrome 200 × 200 dashboard for the 1.54-inch panel."""
from .common import (
    LINE_BADGES,
    LOOKAHEAD_DAYS,
    LOW_BATTERY_V,
    OVERVIEW_DAYS,
    Dashboard,
    agenda_rows,
    auto_choice,
    battery_pct,
    by_day_order,
    day_bounds,
    day_items,
    draw_battery,
    draw_weather_icon,
    fit,
    overview_days,
    short_place,
    wrap,
)

W = H = 200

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


def draw_week(d, F, items, now):
    """The overview: one row per day that has events."""
    days = overview_days(items, now)
    if not days:
        draw_message(d, F, f"Nothing in the next {OVERVIEW_DAYS // 7} weeks")
    for k, (n, events) in enumerate(days):
        draw_day_row(d, F, now, n, events, BODY_TOP + 1 + k * 22, with_date=True)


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


def draw_departures(d, F, data):
    """Next departures from DEPARTURE_STOPS (clock times, so they stay right while the panel
    sleeps). Bottom line: a problem on your lines, else the battery warning, else the age of
    stale times, else the line status in two words."""
    rows = data.departures or []
    if data.departures is None:
        draw_message(d, F, "Departures unavailable")
    elif not rows:
        draw_message(d, F, "No departures listed")
    style = departure_style(d, F, rows[:4], FS_DEPARTURE)
    for k, x in enumerate(rows[:4]):
        draw_departure_row(d, F, x, BODY_TOP + 1 + k * 33, FS_DEPARTURE, style)

    status = data.line_status
    if status and status[0]:
        draw_disruption_bar(d, F, status[0], 170, 30)
    elif data.battery is not None and data.battery < LOW_BATTERY_V:
        draw_bar(d, F, "Battery low", 170, 30)
    else:
        d.line((0, 170, W - 1, 170), fill=0, width=2)
        if data.stale_departures_since:
            text = data.stale_departures_since.strftime("Times as of %H:%M")
        elif status is None:
            text = "No line status"
        else:
            text = "Service closed" if status[1] else "Good service"
        d.text((W // 2, 174), text, font=F.cb(FS_ROW), fill=0, anchor="ma")


def draw_slots(d, F, data, y, day_rows, after_day):
    """Fill [y, BODY_BOTTOM] with rows, in order: the day's other events ("+N" on the last if
    they don't all fit), a disruption on your lines (outside COMMUTE_WINDOW; inside it the
    footer carries it), departures (inside COMMUTE_WINDOW only, as they change on every wake),
    then the following days that have events."""
    cap = (BODY_BOTTOM + 2 - y) // ROW_PITCH
    if cap <= 0:
        return
    items, now = data.items, data.now
    slots = [("event", r) for r in day_rows]
    status = data.line_status
    if status and status[0] and not data.commute:
        slots.append(("disruption", status[0]))
    if data.commute:
        slots += [("departure", x) for x in (data.departures or [])[:2]]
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


def draw_header(d, F, now, fc):
    """One line: weekday and date, then the outdoor forecast as an icon and the day's high.
    No clock: the panel only refreshes when the bitmap changes, so a clock would force a
    refresh on every wake and still be up to 15 minutes stale."""
    right = W - 4
    label = None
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


def draw_footer(d, F, data):
    """Bottom line of the calendar views, by priority: a disruption on your lines during
    COMMUTE_WINDOW, the battery warning, stale calendar data, else the room readings."""
    t, rh, bat = data.temperature, data.humidity, data.battery
    status = data.line_status
    if status and status[0] and data.commute:
        draw_disruption_bar(d, F, status[0], 170, 30)
    elif bat is not None and bat < LOW_BATTERY_V:
        draw_bar(d, F, "Battery low", 170, 30)
        draw_battery(d, W - 28, 179, battery_pct(bat), ink=1)
    else:
        d.line((0, 170, W - 1, 170), fill=0, width=2)
        room = ("--°" if t is None else f"{t:.1f}°") + " · " + ("--%" if rh is None else f"{rh:.0f}%")
        d.text((6, 175), "Calendar offline" if data.calendar_stale else "Room " + room,
               font=F.c(FS_SMALL), fill=0)
        draw_battery(d, W - 28, 179, battery_pct(bat))


def draw(d, F, data: Dashboard):
    now, view = data.now, data.view
    draw_header(d, F, now, data.forecast)
    if view == "tfl":
        draw_departures(d, F, data)
    else:
        items = data.items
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
                draw_slots(d, F, data, y + 3, [r for r in rows if r is not first], n)
        draw_footer(d, F, data)


def draw_error(d, fonts, message):
    d.text((4, 2), "Renderer error", font=fonts.cb(FS_HEADER), fill=0)
    d.line((0, 30, W - 1, 30), fill=0, width=2)
    for k, line in enumerate(wrap(d, message, fonts.c(FS_SMALL), W - 8, lines=7)):
        d.text((4, BODY_TOP + k * 22), line, font=fonts.c(FS_SMALL), fill=0)
