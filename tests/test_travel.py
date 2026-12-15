"""Jet lag model (app/travel.py) and its surfaces: MCP tools, workout context, email,
dashboard."""

import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

import app.db as db_module
from app.db import init_db
from app.travel import (
    habitual_sleep, plan_day, plan_trip, public_plan, route_shift, travel_plans,
    validate_flight,
)

HAB = {"bed_h": 23.0, "wake_h": 7.0, "source": "default"}
ZRH_PHL = {"disruption_id": 1, "description": "ZRH→PHL", "origin_tz": "Europe/Zurich",
           "dest_tz": "America/New_York", "depart": "2026-12-18T10:15", "arrive": "2026-12-18T13:20"}
PHL_ZRH = {"disruption_id": 2, "description": "PHL→ZRH", "origin_tz": "America/New_York",
           "dest_tz": "Europe/Zurich", "depart": "2026-12-27T18:40", "arrive": "2026-12-28T08:15"}


@pytest.fixture(autouse=True)
def tmp_db(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setattr(db_module, "DB_PATH", path)
    init_db(path)
    yield path


def _days(plan):
    return {d["date"]: d for d in plan["days"]}


# ── model ────────────────────────────────────────────────────────────────────

def test_route_shift_goes_the_long_way_for_big_eastward_shifts():
    assert route_shift(6) == 6
    assert route_shift(-6) == -6
    assert route_shift(9) == 9
    assert route_shift(10) == -14      # antidromic: delay instead
    assert route_shift(18) == -6       # wraps
    assert route_shift(-14) == -14     # 14h west is 10h east → still delayed the long way


def test_westbound_morning_flight():
    plan = plan_trip(ZRH_PHL, HAB)
    assert (plan["shift_h"], plan["direction"], plan["antidromic"]) == (-6, "delay", False)
    # a 10:15 departure leaves no room to sleep later beforehand
    assert plan["preflight_shift_h"] == 0 and plan["plan_start"] == "2026-12-18"
    assert plan["expected_adapted_date"] == "2026-12-22"   # 1.5h/day from the travel day
    day = _days(plan)["2026-12-18"]
    assert day["phase"] == "travel" and day["tz"] == "America/New_York"
    # CBTmin 04:30 Zurich = 22:30 Philadelphia: evening light delays, so seek it then
    assert day["seek_light"] == "18:30–22:30"
    assert day["target_bed"] == "23:00" and day["target_wake"] is None
    assert day["body_clock_offset_h"] == 6           # body ahead of local
    assert any("stay awake" in n for n in day["notes"])   # not "sleep through the body's morning"
    # evening (body-time) exercise delays the clock
    assert day["train_window"] == "13:45–16:00"
    later = _days(plan)["2026-12-20"]
    assert later["phase"] == "adapting" and later["remaining_shift_h"] == 3


def test_eastbound_overnight_flight():
    plan = plan_trip(PHL_ZRH, HAB)
    assert (plan["shift_h"], plan["direction"]) == (6, "advance")
    assert plan["preflight_shift_h"] == 2 and plan["plan_start"] == "2026-12-25"
    assert plan["expected_adapted_date"] == "2026-12-31"
    days = _days(plan)
    assert [days[d]["target_bed"] for d in ("2026-12-25", "2026-12-26")] == ["22:00", "21:00"]
    assert days["2026-12-27"]["target_wake"] == "05:00"
    travel = days["2026-12-27"]
    assert travel["tz"] == "America/New_York" and travel["target_bed"] is None
    assert any("sleep 00:45–07:00 destination time" in n for n in travel["notes"])
    arrival = days["2026-12-28"]
    assert arrival["phase"] == "arrival" and arrival["tz"] == "Europe/Zurich"
    # morning light after CBTmin advances; nothing before landing
    assert arrival["seek_light"].startswith("08:15")
    assert arrival["body_clock_offset_h"] == -3      # body behind local
    assert [d["day"] for d in plan["days"]] == list(range(1, len(plan["days"]) + 1))


def test_in_flight_sleep_times_are_rounded_to_quarter_hours():
    hab = {"bed_h": 0.5, "wake_h": 7.62, "source": "sleep_history"}   # wake 07:37
    note = next(n for n in _days(plan_trip(PHL_ZRH, hab))["2026-12-27"]["notes"] if "sleep" in n)
    assert "00:45–07:30 destination time" in note
    # a departure at 00:35 destination time doesn't round back to 00:30, before take-off
    f = dict(PHL_ZRH, depart="2026-12-27T18:35", arrive="2026-12-28T07:10")
    note = next(n for n in _days(plan_trip(f, hab))["2026-12-27"]["notes"] if "sleep" in n)
    assert "00:45–07:00 destination time" in note


def test_small_shift_needs_no_plan():
    f = dict(ZRH_PHL, dest_tz="Europe/London", arrive="2026-12-18T11:00")
    assert plan_trip(f, HAB) is None


def test_big_eastward_shift_is_antidromic():
    # London → Brisbane is 10h east in January; the clock gets there by delaying 14h
    f = {"disruption_id": 3, "description": "LHR→BNE", "origin_tz": "Europe/London",
         "dest_tz": "Australia/Brisbane", "depart": "2027-01-10T21:00", "arrive": "2027-01-12T05:00"}
    plan = plan_trip(f, HAB)
    assert plan["antidromic"] and plan["direction"] == "delay" and plan["shift_h"] == -14
    # 8h west the short way round is plain westward, not antidromic
    f = dict(f, origin_tz="America/Los_Angeles", dest_tz="Asia/Singapore", arrive="2027-01-12T07:00")
    plan = plan_trip(f, HAB)
    assert not plan["antidromic"] and plan["shift_h"] == -8


def test_red_eye_after_midnight_belongs_to_the_evening_before():
    f = {"disruption_id": 4, "description": "JFK→NRT", "origin_tz": "America/New_York",
         "dest_tz": "Asia/Tokyo", "depart": "2027-01-10T01:30", "arrive": "2027-01-11T05:30"}
    days = _days(plan_trip(f, HAB))
    travel = days["2027-01-09"]
    assert travel["phase"] == "travel" and travel["tz"] == "America/New_York"
    assert travel["target_bed"] is None
    # nothing advised after the 01:30 take-off
    for key in ("seek_light", "avoid_light", "train_window"):
        if travel[key]:
            end = travel[key].split("–")[1]
            assert end <= "23:59" and not ("00:00" < end < "07:00" and end > "01:30"), (key, travel[key])
    assert days["2027-01-10"]["phase"] == "in_flight"
    assert days["2027-01-11"]["phase"] == "arrival"


def test_date_spent_in_the_air_gets_no_targets():
    f = {"disruption_id": 5, "description": "LAX→BNE", "origin_tz": "America/Los_Angeles",
         "dest_tz": "Australia/Brisbane", "depart": "2027-01-10T22:00", "arrive": "2027-01-12T06:00"}
    day = _days(plan_trip(f, HAB))["2027-01-11"]
    assert day["phase"] == "in_flight"
    assert (day["target_wake"], day["target_bed"], day["seek_light"], day["train_window"]) == (None,) * 4


def test_validate_flight():
    ok = ("Europe/Zurich", "America/New_York", "2026-12-18T10:15", "2026-12-18T13:20")
    assert validate_flight(*ok) is None
    assert validate_flight(None, None, None, None) is None
    assert "all of" in validate_flight("Europe/Zurich", None, None, None)
    assert "unknown timezone" in validate_flight("Mars/Base", *ok[1:])
    assert "local time" in validate_flight(*ok[:2], "tomorrow", ok[3])
    assert "local time" in validate_flight(*ok[:2], "2026-12-18T10:15+01:00", ok[3])
    # arrival before departure once each is read in its own zone
    assert "not after" in validate_flight(*ok[:2], "2026-12-18T10:15", "2026-12-18T04:00")


# ── DB: habitual sleep, chaining ─────────────────────────────────────────────

def _seed_nights(end: date, n: int, wake: float, in_bed_min: float):
    conn = sqlite3.connect(str(db_module.DB_PATH))
    for i in range(n):
        d = (end - timedelta(days=i)).isoformat()
        for metric, value in (("sleep_wake_hour", wake), ("sleep_duration_min", in_bed_min),
                              ("sleep_awake_min", 0)):
            conn.execute("INSERT INTO raw_daily_metrics(date, source, metric, value, fetched_at) "
                         "VALUES (?,?,?,?,?)", (d, "garmin", metric, value, d))
    conn.commit()
    conn.close()


def test_habitual_sleep_from_history_and_default():
    with db_module.db() as conn:
        assert habitual_sleep(conn, "2026-12-15")["source"] == "default"
    _seed_nights(date(2026, 12, 15), 10, 6.5, 450)
    with db_module.db() as conn:
        h = habitual_sleep(conn, "2026-12-15")
    assert h["source"] == "sleep_history"
    assert h["wake_h"] == pytest.approx(6.5) and h["bed_h"] == pytest.approx(23.0)


def _add(**kw):
    from app.mcp_server import add_disruption
    return add_disruption(**kw)


def test_short_trip_return_starts_from_where_outbound_left_the_clock():
    _add(start_date="2026-12-18", description="out", impact="no_training",
         origin_tz="Europe/Zurich", dest_tz="America/New_York",
         depart="2026-12-18T10:15", arrive="2026-12-18T13:20")
    _add(start_date="2026-12-20", description="back",
         origin_tz="America/New_York", dest_tz="Europe/Zurich",
         depart="2026-12-20T18:40", arrive="2026-12-21T08:15")
    with db_module.db() as conn:
        out, back = travel_plans(conn, date(2026, 12, 15))
    # outbound only got 3h (Dec 18 + 19) of its 6h before the return: 3h to undo, not 6
    assert back["shift_h"] == 3
    assert out["cut_short_by"] == back["disruption_id"] and out["expected_adapted_date"] is None
    assert out["days"][-1]["date"] < back["plan_start"]


# ── MCP tools ────────────────────────────────────────────────────────────────

def test_add_disruption_with_flight_reports_plan_and_defaults_end_to_arrival():
    out = _add(start_date="2026-12-27", description="PHL→ZRH",
               origin_tz="America/New_York", dest_tz="Europe/Zurich",
               depart="2026-12-27T18:40", arrive="2026-12-28T08:15")
    assert "Jet lag plan: 6h eastward, from 2026-12-25" in out
    assert "adjusted by about 2026-12-31" in out
    from app.mcp_server import list_disruptions
    row = list_disruptions(include_past=True)[0]
    assert row["end_date"] == "2026-12-28"
    assert row["flight"] == {"origin_tz": "America/New_York", "dest_tz": "Europe/Zurich",
                             "depart": "2026-12-27T18:40", "arrive": "2026-12-28T08:15"}


def test_add_disruption_flight_validation():
    assert "all of" in _add(start_date="2026-12-18", description="x", origin_tz="Europe/Zurich")
    assert "only go on kind='travel'" in _add(
        start_date="2026-12-18", description="x", kind="work",
        origin_tz="Europe/Zurich", dest_tz="America/New_York",
        depart="2026-12-18T10:15", arrive="2026-12-18T13:20")
    # retry is still idempotent with flight details
    kw = dict(start_date="2026-12-18", description="x", origin_tz="Europe/Zurich",
              dest_tz="America/New_York", depart="2026-12-18T10:15", arrive="2026-12-18T13:20")
    assert "Added" in _add(**kw) and "already exists" in _add(**kw)


def test_amend_flight_time_and_clear():
    from app.mcp_server import amend_disruption, list_disruptions
    _add(start_date="2026-12-18", description="x", origin_tz="Europe/Zurich",
         dest_tz="America/New_York", depart="2026-12-18T10:15", arrive="2026-12-18T13:20")
    did = list_disruptions(include_past=True)[0]["id"]
    out = amend_disruption(did, depart="2026-12-18T12:15", arrive="2026-12-18T15:20")
    assert "Updated" in out and "Jet lag plan" in out
    assert list_disruptions(include_past=True)[0]["flight"]["depart"] == "2026-12-18T12:15"
    assert "not after" in amend_disruption(did, arrive="2026-12-18T05:00")
    # rebooked onto an overnight: the end date follows the arrival
    amend_disruption(did, depart="2026-12-18T18:00", arrive="2026-12-19T08:00",
                     origin_tz="America/New_York", dest_tz="Europe/Zurich")
    assert list_disruptions(include_past=True)[0]["end_date"] == "2026-12-19"
    assert "Updated" in amend_disruption(did, clear_flight=True)
    assert "flight" not in list_disruptions(include_past=True)[0]


def test_get_jet_lag_plan(monkeypatch):
    import app.mcp_server as m
    monkeypatch.setattr(m, "_home_today", lambda: "2026-12-15")
    _add(start_date="2026-12-18", description="out", origin_tz="Europe/Zurich",
         dest_tz="America/New_York", depart="2026-12-18T10:15", arrive="2026-12-18T13:20")
    plans = m.get_jet_lag_plan()["plans"]
    assert len(plans) == 1 and plans[0]["direction"] == "delay"
    assert all(not k.startswith("_") for d in plans[0]["days"] for k in d)
    assert "error" in m.get_jet_lag_plan(disruption_id=999)


def test_sleep_vs_plan_flags_off_plan_wakes(monkeypatch):
    import app.mcp_server as m
    monkeypatch.setattr(m, "_home_today", lambda: "2026-12-21")
    _add(start_date="2026-12-18", description="out", origin_tz="Europe/Zurich",
         dest_tz="America/New_York", depart="2026-12-18T10:15", arrive="2026-12-18T13:20")
    _seed_nights(date(2026, 12, 21), 3, 4.0, 420)   # waking at 4am, 3h before the target
    plan = m.get_jet_lag_plan()["plans"][0]
    assert plan["sleep_vs_plan"]["off_plan"] is True
    assert plan["sleep_vs_plan"]["nights"][0]["off_by_h"] == -3


def test_old_table_gets_flight_columns(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    conn.execute("""CREATE TABLE training_disruptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, start_date TEXT NOT NULL, end_date TEXT,
        kind TEXT NOT NULL, impact TEXT NOT NULL, description TEXT NOT NULL,
        created_at TEXT NOT NULL)""")
    conn.commit()
    conn.close()
    init_db(path)
    cols = {r[1] for r in sqlite3.connect(str(path)).execute("PRAGMA table_info(training_disruptions)")}
    assert {"origin_tz", "dest_tz", "depart_local", "arrive_local"} <= cols


# ── workout context, email ───────────────────────────────────────────────────

def test_workout_context_has_jet_lag_and_keeps_trip_recent_while_adjusting():
    from app.mcp_server import get_workout_context
    _add(start_date="2026-12-27", description="PHL→ZRH",
         origin_tz="America/New_York", dest_tz="Europe/Zurich",
         depart="2026-12-27T18:40", arrive="2026-12-28T08:15")
    ctx = get_workout_context(date="2026-12-23")
    assert ctx["jet_lag"]["upcoming"][0]["plan_start"] == "2026-12-25"
    assert "today" not in ctx["jet_lag"]
    ctx = get_workout_context(date="2026-12-28")
    assert ctx["jet_lag"]["today"]["today"]["phase"] == "arrival"
    # ended Dec 28, still adjusting on Dec 30 (2 days later) and beyond the 3-day window
    ctx = get_workout_context(date="2026-12-30")
    assert ctx["disruptions"]["recent"][0]["description"] == "PHL→ZRH"
    assert ctx["jet_lag"]["today"]["today"]["phase"] == "adapting"


def test_email_renders_jet_lag_block():
    from app.email_render import render_daily_email
    plan = plan_trip(ZRH_PHL, HAB)
    ctx = {"jet_lag": {"today": plan_day([plan], date(2026, 12, 18))}}
    r = render_daily_email(ctx, session_type="rest")
    for needle in ("Jet lag — day 1 of 4 (6h west, clock times in America/New_York)",
                   "Seek bright light 18:30–22:30", "No caffeine after 17:00", "Bed ~23:00"):
        assert needle in r["html"] and needle in r["text"], needle
    assert "Jet lag" not in render_daily_email({}, session_type="rest")["text"]


# ── dashboard ────────────────────────────────────────────────────────────────

def test_dashboard_shows_travel_line_and_jet_lag_card(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.dashboard import router
    monkeypatch.setenv("MAINSPRING_PASSWORD", "pw")
    monkeypatch.setenv("HOME_TZ", "UTC")
    today = datetime.now(timezone.utc).date()
    dep = today.isoformat()
    _add(start_date=dep, description="Flight to Philly", impact="no_training",
         origin_tz="Europe/Zurich", dest_tz="America/New_York",
         depart=f"{dep}T10:15", arrive=f"{dep}T13:20")
    _add(start_date=(today + timedelta(days=5)).isoformat(), description="Work offsite",
         kind="work", impact="schedule_only")
    # the live bedtime script only renders with a wake time
    _seed_nights(today, 7, 7.0, 480)
    app = FastAPI()
    app.include_router(router)
    r = TestClient(app, headers={"Authorization": "Bearer pw"}).get("/dashboard")
    assert r.status_code == 200, r.text[-400:]
    assert "Flight to Philly" in r.text and "no training" in r.text
    assert "Work offsite" in r.text and "5 days away" in r.text
    assert 'id="jet-lag-card"' in r.text and "Seek bright light" in r.text
    assert "var overnightFlight = false;" in r.text
