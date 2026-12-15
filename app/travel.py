"""Training disruptions (travel, illness, injury, busy weeks) and jet lag planning.

Shared by the MCP server and the dashboard, so neither has to import the other.

Jet lag model
─────────────
A deliberately simple, rule-based planner in the style of published travel
protocols (Eastman, C.I. & Burgess, H.J. (2009). "How to travel the world without
jet lag." Sleep Med Clin 4(2):241-255), not a light-driven oscillator model: those
need a record of light exposure, which no wearable here provides, and without it
their extra precision would be fake.

- The body clock is tracked as a single number, the UTC offset it is entrained to.
  It starts at the origin's offset (or wherever a previous trip left it), and moves
  toward the destination's offset at most ADVANCE_RATE_H per day when it has to run
  earlier (eastward) and DELAY_RATE_H per day when it has to run later (westward):
  the circadian clock's natural period is a little over 24h, so delaying is easier.
- For eastward shifts larger than ANTIDROMIC_THRESHOLD_H the clock usually re-entrains
  by delaying the long way round, so the plan does the same.
- The core body temperature minimum (CBTmin), the reference point for the light
  phase response curve, sits ~CBTMIN_BEFORE_WAKE_H before habitual wake. Light in the
  hours before CBTmin delays the clock; light in the hours after it advances it
  (Khalsa, S.B. et al. (2003). J Physiol 549:945-952). So the plan says when to seek
  and when to avoid bright light, in local clock time, from where CBTmin falls today.
- Exercise shifts the clock too, more weakly: early-morning and early-afternoon
  (body time) exercise advances it, evening exercise delays it (Youngstedt, S.D. et
  al. (2019). J Physiol 597(8):2253-2268). That sets each day's training window.
- Caffeine within ~6h of bed measurably disrupts sleep (Drake, C. et al. (2013).
  J Clin Sleep Med 9(11):1195-1200), so the cutoff is CAFFEINE_CUTOFF_H before the
  target bedtime.
- After arrival the target sleep times are the athlete's usual ones on the local
  clock: adopting the destination schedule at once is standard advice, and the light
  timing does the work of moving the clock.
- Before departure, the plan shifts sleep by up to PREFLIGHT_RATE_H per night for
  PREFLIGHT_DAYS nights in the direction of travel, never so late that the wake on
  departure morning gets too close to the flight.

The model assumes the plan is followed; it doesn't measure the body clock. Post-arrival
sleep timing is compared with the plan so a planner can see when reality diverges.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# ── disruptions ──────────────────────────────────────────────────────────────

DISRUPTION_KINDS = ("travel", "illness", "injury", "work", "other")
DISRUPTION_IMPACTS = ("no_training", "reduced", "schedule_only")
# How far ahead / behind planning looks: far enough to move a quality session around a
# trip, and to explain post-flight HRV/sleep dips for a few days (longer while a jet lag
# plan says the body clock is still adjusting).
DISRUPTION_LOOKAHEAD_DAYS = 14
DISRUPTION_AFTERMATH_DAYS = 3

DISRUPTION_COLS = ("id, start_date, end_date, kind, impact, description, "
                   "origin_tz, dest_tz, depart_local, arrive_local")


def disruption_row(r) -> dict:
    item = {"id": r[0], "start_date": r[1], "end_date": r[2], "kind": r[3],
            "impact": r[4], "description": r[5]}
    if all(r[6:10]):
        item["flight"] = {"origin_tz": r[6], "dest_tz": r[7],
                          "depart": r[8], "arrive": r[9]}
    return item


def parse_tz(name: str | None) -> ZoneInfo | None:
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return None


def parse_local_dt(value: str | None) -> datetime | None:
    """A naive local date-time 'YYYY-MM-DDTHH:MM' (seconds optional)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo is None else None


def validate_flight(origin_tz, dest_tz, depart, arrive) -> str | None:
    """Error string, or None. All four must be given together, or none."""
    given = [v is not None for v in (origin_tz, dest_tz, depart, arrive)]
    if not any(given):
        return None
    if not all(given):
        return "Error: flight details need all of origin_tz, dest_tz, depart and arrive"
    o, d = parse_tz(origin_tz), parse_tz(dest_tz)
    if o is None:
        return f"Error: unknown timezone '{origin_tz}' (use an IANA name, e.g. 'Europe/Zurich')"
    if d is None:
        return f"Error: unknown timezone '{dest_tz}' (use an IANA name, e.g. 'America/New_York')"
    dep, arr = parse_local_dt(depart), parse_local_dt(arrive)
    if dep is None:
        return f"Error: depart must be a local time 'YYYY-MM-DDTHH:MM' in origin_tz, got '{depart}'"
    if arr is None:
        return f"Error: arrive must be a local time 'YYYY-MM-DDTHH:MM' in dest_tz, got '{arrive}'"
    dep_utc, arr_utc = dep.replace(tzinfo=o), arr.replace(tzinfo=d)
    if arr_utc <= dep_utc:
        return "Error: arrive is not after depart (check the times are each in their own timezone)"
    if arr_utc - dep_utc > timedelta(hours=40):
        return "Error: flight is over 40 hours long; check depart/arrive"
    return None


# ── jet lag ──────────────────────────────────────────────────────────────────

ADVANCE_RATE_H = 1.0
DELAY_RATE_H = 1.5
ANTIDROMIC_THRESHOLD_H = 9.0
MIN_SHIFT_H = 3.0            # smaller shifts: keep the local schedule, no plan needed
PREFLIGHT_DAYS = 2
PREFLIGHT_RATE_H = 1.0
DEPARTURE_BUFFER_H = 3.0     # latest wake on departure day = departure − this
CBTMIN_BEFORE_WAKE_H = 2.5
LIGHT_WINDOW_H = 4.0
CAFFEINE_CUTOFF_H = 6.0
TRAIN_BEFORE_BED_H = 2.0
DEFAULT_BED_H, DEFAULT_WAKE_H = 23.0, 7.0
MAX_PLAN_DAYS = 21
CHAIN_LOOKBACK_DAYS = 30


def _offset_h(tz: ZoneInfo, when: datetime) -> float:
    return when.astimezone(tz).utcoffset().total_seconds() / 3600


def _day_offset_h(tz: ZoneInfo, d: date) -> float:
    return _offset_h(tz, datetime(d.year, d.month, d.day, 12, tzinfo=tz))


def _wrap(h: float) -> float:
    """Into [−12, 12)."""
    return ((h + 12) % 24) - 12


def route_shift(delta_h: float) -> float:
    """Signed shift the body clock will actually make: + = advance (run earlier),
    − = delay. Large eastward shifts go the long way round by delaying."""
    delta = _wrap(delta_h)
    if delta > ANTIDROMIC_THRESHOLD_H:
        delta -= 24
    return delta


def _fmt(h: float | None) -> str | None:
    if h is None:
        return None
    m = int(round(h * 4)) * 15 % (24 * 60)
    return f"{m // 60:02d}:{m % 60:02d}"


def _clip(window: tuple[float, float], awake: tuple[float, float],
          min_h: float = 0.5) -> tuple[float, float] | None:
    """Part of a clock window that falls within the waking interval, trying the window a
    day either side since both may wrap midnight. None if under min_h of overlap."""
    best = None
    for k in (-24, 0, 24):
        a, b = window[0] + k, window[1] + k
        lo, hi = max(a, awake[0]), min(b, awake[1])
        if hi - lo >= min_h and (best is None or hi - lo > best[1] - best[0]):
            best = (lo, hi)
    return best


def _span(w: tuple[float, float] | None) -> str | None:
    return f"{_fmt(w[0])}–{_fmt(w[1])}" if w else None


def _circular_mean_hours(hours: list[float]) -> float | None:
    if not hours:
        return None
    s = sum(math.sin(h / 24 * 2 * math.pi) for h in hours)
    c = sum(math.cos(h / 24 * 2 * math.pi) for h in hours)
    if s == 0 and c == 0:
        return None
    return (math.atan2(s, c) / (2 * math.pi) * 24) % 24


def habitual_sleep(conn: sqlite3.Connection, end_date: str, window_days: int = 21) -> dict:
    """Usual bed and wake times on the local clock, from the nights before end_date.
    Local-clock hours stay meaningful across a trip as long as the athlete keeps a
    similar local schedule wherever they are, which is the assumption the plan makes."""
    from app.readiness import _nights_from_db
    nights = _nights_from_db(conn, end_date, window_days)
    wakes = [n["wake_hour"] for n in nights.values() if n["wake_hour"] is not None]
    beds = [(n["wake_hour"] - n["time_in_bed_min"] / 60) % 24
            for n in nights.values() if n["wake_hour"] is not None and n["time_in_bed_min"]]
    if len(wakes) >= 5 and len(beds) >= 5:
        return {"bed_h": _circular_mean_hours(beds), "wake_h": _circular_mean_hours(wakes),
                "source": "sleep_history"}
    return {"bed_h": DEFAULT_BED_H, "wake_h": DEFAULT_WAKE_H, "source": "default"}


def _in_flight_note(depart: datetime, arrive: datetime, dest_tz: ZoneInfo, habitual: dict,
                    body_offset_h: float) -> str:
    """When to sleep on the plane: the part of the flight that falls in the destination's
    night on the usual schedule, as long as it's also (late) night for the body — a
    westbound morning flight overlaps the destination's night too, but sleeping through
    the body's morning would only make the first evening harder."""
    best = None
    arr_local = arrive.astimezone(dest_tz)
    for back in range(0, 3):
        night = arr_local.date() - timedelta(days=back)
        bed = datetime(night.year, night.month, night.day, tzinfo=dest_tz) + timedelta(hours=habitual["bed_h"])
        wake = bed + timedelta(hours=(habitual["wake_h"] - habitual["bed_h"]) % 24)
        lo, hi = max(bed, depart), min(wake, arrive)
        if hi > lo and (best is None or hi - lo > best[1] - best[0]):
            best = (lo, hi)
    body_night = False
    if best:
        mid = best[0] + (best[1] - best[0]) / 2
        u = mid.astimezone(timezone.utc)
        body_h = (u.hour + u.minute / 60 + body_offset_h) % 24
        # within the usual night, widened by 3h before bed and 1h after wake
        start, length = (habitual["bed_h"] - 3) % 24, (habitual["wake_h"] - habitual["bed_h"]) % 24 + 4
        body_night = (body_h - start) % 24 <= length
    if best and body_night and best[1] - best[0] >= timedelta(hours=2):
        # On the quarter hour like every other time in the plan, rounded inward (start up,
        # end down) so the window never begins before take-off or ends after landing.
        lo_t, hi_t = (t.astimezone(dest_tz) for t in best)
        lo = _fmt(math.ceil((lo_t.hour * 60 + lo_t.minute) / 15) * 15 / 60)
        hi = _fmt(math.floor((hi_t.hour * 60 + hi_t.minute) / 15) * 15 / 60)
        return (f"On the plane: sleep {lo}–{hi} destination time "
                "(eye mask, earplugs; skip caffeine and alcohol before it).")
    if arrive - depart >= timedelta(hours=4):
        return ("On the plane: stay awake as much as you can (naps of 30 min or less), "
                "so you're sleepy at local bedtime.")
    return ""


def plan_trip(flight: dict, habitual: dict, start_offset_h: float | None = None) -> dict | None:
    """Day-by-day jet lag plan for one flight, or None when the shift is too small to need
    one. flight: {disruption_id, description, origin_tz, dest_tz, depart, arrive} with
    depart/arrive local 'YYYY-MM-DDTHH:MM' strings. start_offset_h: the UTC offset the
    body clock is entrained to before the trip (default: the origin's)."""
    o, dz = parse_tz(flight["origin_tz"]), parse_tz(flight["dest_tz"])
    dep_naive, arr_naive = parse_local_dt(flight["depart"]), parse_local_dt(flight["arrive"])
    if not (o and dz and dep_naive and arr_naive):
        return None
    dep, arr = dep_naive.replace(tzinfo=o), arr_naive.replace(tzinfo=dz)
    if arr <= dep:
        return None
    dest_off = _offset_h(dz, arr)
    body = _offset_h(o, dep) if start_offset_h is None else start_offset_h
    shift = route_shift(dest_off - body)
    antidromic = (shift > 0) != (_wrap(dest_off - body) > 0)
    if abs(shift) < MIN_SHIFT_H:
        return None
    sign = 1 if shift > 0 else -1
    direction = "advance" if sign > 0 else "delay"
    dep_date, arr_date = dep_naive.date(), arr_naive.date()
    dep_h = dep_naive.hour + dep_naive.minute / 60
    arr_h = arr_naive.hour + arr_naive.minute / 60
    bed_h, wake_h = habitual["bed_h"], habitual["wake_h"]
    cbt_h = wake_h - CBTMIN_BEFORE_WAKE_H   # on the clock the body is entrained to
    # A departure before the usual wake time (a 01:30 red-eye) belongs to the evening
    # before: that's the last day spent at the origin, so it's the travel day.
    travel_date = dep_date - timedelta(days=1) if dep_h < wake_h else dep_date
    dep_h_travel = dep_h + 24 * (dep_date - travel_date).days

    # Pre-flight sleep shift, capped by the shift itself and (when going later) by having
    # to be up in time for the flight.
    # No pre-flight shift while still adjusting to a previous trip (start_offset_h given):
    # its days would overlap that trip's plan, and the body isn't settled anyway.
    pre_total = min(PREFLIGHT_DAYS * PREFLIGHT_RATE_H, abs(shift)) if start_offset_h is None else 0.0
    if sign < 0:
        pre_total = max(0.0, min(pre_total, dep_h_travel - DEPARTURE_BUFFER_H - wake_h))
    if pre_total < 0.5:
        pre_total = 0.0
    n_pre = math.ceil(pre_total / PREFLIGHT_RATE_H - 1e-9) if pre_total else 0
    pre_cum = [min((k + 1) * PREFLIGHT_RATE_H, pre_total) for k in range(n_pre)]  # per night
    plan_start = travel_date - timedelta(days=n_pre)

    days = []
    d = plan_start
    adapted = None
    while len(days) < MAX_PLAN_DAYS:
        if d < travel_date:
            phase, tz = "pre_flight", o
        elif d == travel_date:
            phase, tz = "travel", (dz if arr_date <= travel_date else o)
        elif d < arr_date:
            phase, tz = "in_flight", dz     # a whole date in the air (long-haul, dateline)
        elif d == arr_date:
            phase, tz = "arrival", dz
        else:
            phase, tz = "adapting", dz
        remaining = route_shift(dest_off - body)
        if phase == "adapting" and abs(remaining) < 0.25:
            adapted = d
            break
        local = _day_offset_h(tz, d)
        cbt = cbt_h + local - body          # today's CBTmin on the local clock
        k = (d - plan_start).days
        # Sleep targets: shifted by the pre-flight plan before departure, the usual local
        # times after it. wake = this morning's, bed = tonight's.
        prev_shift = pre_cum[k - 1] if 0 < k <= n_pre else (pre_total if k > n_pre else 0.0)
        tonight_shift = pre_cum[k] if k < n_pre else None
        notes = []
        if phase == "pre_flight":
            wake = wake_h - sign * prev_shift
            bed = bed_h - sign * tonight_shift
            notes.append(f"Shift sleep {'earlier' if sign > 0 else 'later'} to get a head start: "
                         f"{abs(tonight_shift):g}h from your usual by tonight.")
        elif phase == "travel":
            wake = wake_h - sign * pre_total if tz is o else None
            bed = bed_h if tz is dz else None
        elif phase in ("arrival", "in_flight"):
            wake, bed = None, (bed_h if phase == "arrival" else None)
        else:
            wake, bed = wake_h, bed_h
        # Waking interval to clip advice to: from wake (or landing) to bed (or take-off).
        lo = wake if wake is not None else (arr_h if phase == "arrival" else 6.0)
        if phase == "travel" and tz is dz:
            lo = arr_h if arr_date == d else lo
        hi = bed if bed is not None else (dep_h_travel if phase == "travel" else 23.0)
        if hi <= lo:
            hi += 24
        awake = (lo, hi)
        if sign > 0:
            seek, avoid = (cbt, cbt + LIGHT_WINDOW_H), (cbt - LIGHT_WINDOW_H, cbt)
            train = (cbt + 3.0, cbt + 10.0)
        else:
            seek, avoid = (cbt - LIGHT_WINDOW_H, cbt), (cbt, cbt + LIGHT_WINDOW_H)
            train = (cbt - 9.5, cbt - 6.5)
        train_awake = (awake[0] + 0.5, awake[1] - (TRAIN_BEFORE_BED_H if bed is not None else 0.5))
        if phase == "in_flight":
            notes.append("In the air today: follow the in-flight sleep advice from the travel day.")
        if phase == "travel":
            note = _in_flight_note(dep, arr, dz, habitual, body)
            if note:
                notes.append(note)
        if phase in ("travel", "arrival"):
            notes.append("Keep training easy today, if at all: travel days are for moving the clock.")
        days.append({
            "date": d.isoformat(),
            "phase": phase,
            "tz": str(tz),
            "remaining_shift_h": round(abs(remaining), 1),
            "body_clock_offset_h": round(_wrap(body - local), 1),
            "target_wake": _fmt(wake),
            "target_bed": _fmt(bed),
            "seek_light": None if phase == "in_flight" else _span(_clip(seek, awake)),
            "avoid_light": None if phase == "in_flight" else _span(_clip(avoid, awake)),
            "caffeine_cutoff": _fmt(bed - CAFFEINE_CUTOFF_H) if bed is not None else None,
            "train_window": None if phase == "in_flight" else _span(_clip(train, train_awake, min_h=1.0)),
            "notes": notes,
            "_body": body,
        })
        # Overnight step of the body clock.
        if phase == "pre_flight":
            step = sign * (pre_cum[k] - (pre_cum[k - 1] if k else 0.0))
        else:
            rem = route_shift(dest_off - body)
            step = min(ADVANCE_RATE_H, rem) if rem > 0 else max(-DELAY_RATE_H, rem)
        body += step
        d += timedelta(days=1)

    for i, day in enumerate(days):
        day["day"], day["of_days"] = i + 1, len(days)
    return {
        "disruption_id": flight.get("disruption_id"),
        "description": flight.get("description"),
        "origin_tz": flight["origin_tz"],
        "dest_tz": flight["dest_tz"],
        "depart": flight["depart"],
        "arrive": flight["arrive"],
        "shift_h": round(shift, 1),
        "direction": direction,
        "antidromic": antidromic,
        "preflight_shift_h": round(pre_total, 1),
        "habitual": {"bed": _fmt(bed_h), "wake": _fmt(wake_h), "source": habitual["source"]},
        "plan_start": plan_start.isoformat(),
        "expected_adapted_date": adapted.isoformat() if adapted else None,
        "days": days,
    }


def _flight_rows(conn: sqlite3.Connection, since: date) -> list[dict]:
    rows = conn.execute(
        f"SELECT {DISRUPTION_COLS} FROM training_disruptions WHERE kind='travel' "
        "AND origin_tz IS NOT NULL AND dest_tz IS NOT NULL "
        "AND depart_local IS NOT NULL AND arrive_local IS NOT NULL AND start_date >= ?",
        (since.isoformat(),),
    ).fetchall()
    flights = []
    for r in rows:
        item = disruption_row(r)
        f = item.get("flight")
        o = parse_tz(f["origin_tz"]) if f else None
        dep = parse_local_dt(f["depart"]) if f else None
        if not (o and dep):
            continue
        flights.append({"disruption_id": item["id"], "description": item["description"],
                        **f, "_dep_utc": dep.replace(tzinfo=o).astimezone(timezone.utc)})
    flights.sort(key=lambda f: f["_dep_utc"])
    return flights


def travel_plans(conn: sqlite3.Connection, as_of: date) -> list[dict]:
    """Jet lag plans for flights departing in the last CHAIN_LOOKBACK_DAYS days or later,
    in departure order. A trip that starts before the previous one has finished adjusting
    starts from where that one left the body clock, and the earlier plan is cut short."""
    plans: list[dict] = []
    prev: dict | None = None
    for f in _flight_rows(conn, as_of - timedelta(days=CHAIN_LOOKBACK_DAYS)):
        dep_date = parse_local_dt(f["depart"]).date()
        nominal_start = dep_date - timedelta(days=PREFLIGHT_DAYS)
        start_offset = None
        if prev is not None and (prev["expected_adapted_date"] is None
                                 or prev["expected_adapted_date"] > dep_date.isoformat()):
            # Still adjusting to the previous trip on departure day: start from there.
            carry = [x for x in prev["days"] if x["date"] <= dep_date.isoformat()]
            if carry:
                start_offset = carry[-1]["_body"]
        hab_end = min(nominal_start - timedelta(days=1), as_of).isoformat()
        plan = plan_trip(f, habitual_sleep(conn, hab_end), start_offset)
        if plan is None:
            continue
        if prev is not None and prev["days"] and prev["days"][-1]["date"] >= plan["plan_start"]:
            prev["days"] = [x for x in prev["days"] if x["date"] < plan["plan_start"]]
            prev["expected_adapted_date"] = None
            prev["cut_short_by"] = plan["disruption_id"]
        plans.append(plan)
        prev = plan
    return plans


def public_plan(plan: dict) -> dict:
    out = dict(plan)
    out["days"] = [{k: v for k, v in day.items() if not k.startswith("_")} for day in plan["days"]]
    return out


def plan_day(plans: list[dict], d: date) -> dict | None:
    """Today's entry of the plan that covers date d, with the plan's headline fields."""
    ds = d.isoformat()
    for plan in reversed(plans):
        for day in plan["days"]:
            if day["date"] == ds:
                return {
                    "disruption_id": plan["disruption_id"],
                    "description": plan["description"],
                    "shift_h": plan["shift_h"],
                    "direction": plan["direction"],
                    "expected_adapted_date": plan["expected_adapted_date"],
                    "today": {k: v for k, v in day.items() if not k.startswith("_")},
                }
    return None


def sleep_vs_plan(conn: sqlite3.Connection, plan: dict, as_of: date) -> dict | None:
    """Actual post-arrival wake times against the plan's targets. Sleep timing can't show
    the body clock directly (you can sleep on the local schedule while still jet-lagged),
    but sleep far off plan means the light advice is landing at the wrong times."""
    from app.readiness import _nights_from_db
    targets = {x["date"]: x for x in plan["days"]
               if x["phase"] == "adapting" and x["date"] <= as_of.isoformat() and x["target_wake"]}
    if not targets:
        return None
    nights = _nights_from_db(conn, as_of.isoformat(), CHAIN_LOOKBACK_DAYS)
    rows, offs = [], []
    for ds, day in sorted(targets.items()):
        n = nights.get(ds)
        if not n or n["wake_hour"] is None:
            continue
        th, tm = (int(p) for p in day["target_wake"].split(":"))
        off = _wrap(n["wake_hour"] - (th + tm / 60))
        offs.append(abs(off))
        rows.append({"date": ds, "wake": _fmt(n["wake_hour"]), "target_wake": day["target_wake"],
                     "off_by_h": round(off, 1)})
    if not rows:
        return None
    return {"nights": rows, "off_plan": sum(offs) / len(offs) > 1.5}


def disruptions_context(conn: sqlite3.Connection, today: date,
                        plans: list[dict] | None = None) -> dict:
    """Disruptions relevant to planning on `today`, split into active (covers today),
    upcoming (starts within DISRUPTION_LOOKAHEAD_DAYS) and recent (ended within
    DISRUPTION_AFTERMATH_DAYS, or longer while its jet lag plan still runs), each with
    day offsets so nobody does date math."""
    d = today.isoformat()
    horizon = (today + timedelta(days=DISRUPTION_LOOKAHEAD_DAYS)).isoformat()
    since = (today - timedelta(days=max(DISRUPTION_AFTERMATH_DAYS, MAX_PLAN_DAYS))).isoformat()
    adapting_until = {p["disruption_id"]: (p["days"][-1]["date"] if p["days"] else None)
                      for p in (plans or [])}
    rows = conn.execute(
        f"SELECT {DISRUPTION_COLS} FROM training_disruptions "
        "WHERE start_date <= ? AND (end_date IS NULL OR end_date >= ?) "
        "ORDER BY start_date, id",
        (horizon, since),
    ).fetchall()
    out: dict = {"active": [], "upcoming": [], "recent": []}
    aftermath = (today - timedelta(days=DISRUPTION_AFTERMATH_DAYS)).isoformat()
    for r in rows:
        item = disruption_row(r)
        start = date.fromisoformat(item["start_date"])
        end = date.fromisoformat(item["end_date"]) if item["end_date"] else None
        if start > today:
            item["days_until"] = (start - today).days
            out["upcoming"].append(item)
        elif end is not None and end < today:
            last_plan_day = adapting_until.get(item["id"])
            if item["end_date"] >= aftermath or (last_plan_day and last_plan_day >= d):
                item["days_since_end"] = (today - end).days
                out["recent"].append(item)
        else:
            item["day_of"] = (today - start).days + 1
            out["active"].append(item)
    return out


def jet_lag_context(plans: list[dict], today: date) -> dict:
    """{today: today's plan entry (absent when no plan covers today),
        upcoming: plans starting within the next 3 days}."""
    out: dict = {}
    entry = plan_day(plans, today)
    if entry:
        out["today"] = entry
    soon = (today + timedelta(days=3)).isoformat()
    out["upcoming"] = [
        {"disruption_id": p["disruption_id"], "description": p["description"],
         "plan_start": p["plan_start"], "depart": p["depart"], "shift_h": p["shift_h"],
         "direction": p["direction"]}
        for p in plans if today.isoformat() < p["plan_start"] <= soon
    ]
    return out


def local_offset_shift_h(entry: dict | None) -> float:
    """How many hours to move a clock-time estimate (alertness peak) today: the body runs
    body_clock_offset_h ahead of local, so its events happen that much earlier."""
    if not entry:
        return 0.0
    return -float(entry["today"].get("body_clock_offset_h") or 0.0)
