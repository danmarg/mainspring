"""
Tests for MCP tool logic.
Tests call the underlying functions directly (not via HTTP/MCP protocol),
patching app.db.DB_PATH to use a temp database.
"""

import json
import sqlite3
import tempfile
import pathlib
from datetime import date

import pytest

import app.db as db_module
from app.db import init_db, upsert_raw_metric, utc_now


@pytest.fixture(autouse=True)
def tmp_db(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setattr(db_module, "DB_PATH", path)
    init_db(path)
    yield path


# ── log_meal ─────────────────────────────────────────────────────────────────

def test_log_meal_basic():
    from app.mcp_server import log_meal
    result = log_meal(description="chicken salad", estimated_calories=400, confidence="user_confirmed")
    assert "chicken salad" in result

    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute("SELECT type, description, estimated_calories, confidence FROM manual_logs").fetchone()
    conn.close()
    assert row[0] == "meal"
    assert row[1] == "chicken salad"
    assert row[2] == 400
    assert row[3] == "user_confirmed"


def test_log_meal_with_macros():
    from app.mcp_server import log_meal
    macros = {"protein_g": 40, "carbs_g": 30, "fat_g": 15}
    log_meal(description="steak", estimated_macros=macros, ts="2025-01-01T12:00:00+00:00")

    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute("SELECT estimated_macros_json FROM manual_logs").fetchone()
    conn.close()
    assert json.loads(row[0]) == macros


def test_log_meal_ts_defaults_to_now():
    from app.mcp_server import log_meal
    log_meal(description="oats")

    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute("SELECT ts FROM manual_logs").fetchone()
    conn.close()
    assert row[0] is not None and len(row[0]) > 0


# ── log_caffeine ──────────────────────────────────────────────────────────────

def test_log_caffeine():
    from app.mcp_server import log_caffeine
    result = log_caffeine(description="espresso", amount_mg=65.0, ts="2025-01-01T07:30:00+00:00")
    assert "65mg" in result

    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute("SELECT type, quantity, unit FROM manual_logs").fetchone()
    conn.close()
    assert row[0] == "caffeine"
    assert row[1] == 65.0
    assert row[2] == "mg"


# ── log_alcohol ───────────────────────────────────────────────────────────────

def test_log_alcohol():
    from app.mcp_server import log_alcohol
    result = log_alcohol(description="glass of wine", units=1.5, ts="2025-01-01T20:00:00+00:00")
    assert "1.5 units" in result

    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute("SELECT type, quantity, unit FROM manual_logs").fetchone()
    conn.close()
    assert row[0] == "alcohol"
    assert row[1] == 1.5


# ── amend_log / delete_log ──────────────────────────────────────────────────

def test_amend_log_updates_fields():
    from app.mcp_server import log_caffeine, amend_log, get_logs
    log_caffeine(description="espresso", amount_mg=65.0, ts="2025-01-01T07:30:00+00:00")
    log_id = get_logs(start_date="2025-01-01", end_date="2025-01-01")[0]["id"]

    result = amend_log(log_id=log_id, description="double espresso", quantity=130.0)
    assert f"Amended log {log_id}" in result

    logs = get_logs(start_date="2025-01-01", end_date="2025-01-01")
    assert logs[0]["description"] == "double espresso"
    assert logs[0]["quantity"] == 130.0
    assert logs[0]["unit"] == "mg"  # untouched field preserved


def test_amend_log_estimated_macros():
    from app.mcp_server import log_meal, amend_log, get_logs
    log_meal(description="steak")
    log_id = get_logs(start_date=str(date.today()), end_date=str(date.today()))[0]["id"]

    macros = {"protein_g": 40, "carbs_g": 0, "fat_g": 20}
    amend_log(log_id=log_id, estimated_macros=macros)

    logs = get_logs(start_date=str(date.today()), end_date=str(date.today()))
    assert logs[0]["estimated_macros"] == macros


def test_amend_log_no_fields():
    from app.mcp_server import log_meal, amend_log, get_logs
    log_meal(description="oats")
    log_id = get_logs(start_date=str(date.today()), end_date=str(date.today()))[0]["id"]

    result = amend_log(log_id=log_id)
    assert "No fields" in result


def test_amend_log_missing_id():
    from app.mcp_server import amend_log
    result = amend_log(log_id=9999, description="x")
    assert "Error" in result


def test_delete_log_removes_entry():
    from app.mcp_server import log_alcohol, delete_log, get_logs
    log_alcohol(description="glass of wine", units=1.5, ts="2025-01-01T20:00:00+00:00")
    log_id = get_logs(start_date="2025-01-01", end_date="2025-01-01")[0]["id"]

    result = delete_log(log_id=log_id)
    assert f"Deleted log {log_id}" in result
    assert get_logs(start_date="2025-01-01", end_date="2025-01-01") == []


def test_delete_log_missing_id():
    from app.mcp_server import delete_log
    result = delete_log(log_id=9999)
    assert "Error" in result


# ── get_logs ──────────────────────────────────────────────────────────────────

def test_get_logs_returns_entries():
    from app.mcp_server import log_caffeine, log_alcohol, get_logs
    log_caffeine(description="coffee", amount_mg=80, ts="2025-01-01T08:00:00+00:00")
    log_alcohol(description="beer", units=1.0, ts="2025-01-01T20:00:00+00:00")

    logs = get_logs("2025-01-01", "2025-01-01")
    assert len(logs) == 2
    types = {l["type"] for l in logs}
    assert types == {"caffeine", "alcohol"}


def test_get_logs_type_filter():
    from app.mcp_server import log_caffeine, log_meal, get_logs
    log_caffeine(description="tea", amount_mg=30, ts="2025-01-01T09:00:00+00:00")
    log_meal(description="toast", ts="2025-01-01T08:00:00+00:00")

    logs = get_logs("2025-01-01", "2025-01-01", type="caffeine")
    assert len(logs) == 1
    assert logs[0]["type"] == "caffeine"


def test_get_logs_date_range():
    from app.mcp_server import log_caffeine, get_logs
    log_caffeine(description="morning coffee", amount_mg=80, ts="2025-01-01T08:00:00+00:00")
    log_caffeine(description="afternoon coffee", amount_mg=80, ts="2025-01-03T14:00:00+00:00")

    logs = get_logs("2025-01-01", "2025-01-02")
    assert len(logs) == 1


# ── get_daily_metrics ─────────────────────────────────────────────────────────

def test_get_daily_metrics():
    now = utc_now()
    conn = sqlite3.connect(str(db_module.DB_PATH))
    conn.execute(
        "INSERT INTO daily_metrics(date, hrv, resting_hr, sleep_score, caffeine_mg, alcohol_units, source_flags_json) "
        "VALUES (?,?,?,?,?,?,?)",
        ("2025-01-01", 55.0, 52.0, 78.0, 200.0, 1.5,
         json.dumps({"hrv": "garmin", "resting_hr": "google_health"})),
    )
    conn.commit()
    conn.close()

    from app.mcp_server import get_daily_metrics
    rows = get_daily_metrics("2025-01-01", "2025-01-01")
    assert len(rows) == 1
    assert rows[0]["hrv"] == 55.0
    assert rows[0]["resting_hr"] == 52.0
    assert rows[0]["caffeine_mg"] == 200.0
    # 'garmin' is the default priority and is suppressed; only the deviation is surfaced
    assert rows[0]["sources"] == {"resting_hr": "google_health"}


def test_get_daily_metrics_date_range():
    conn = sqlite3.connect(str(db_module.DB_PATH))
    for d, hrv in [("2025-01-01", 52.0), ("2025-01-02", 55.0), ("2025-01-03", 58.0)]:
        conn.execute(
            "INSERT INTO daily_metrics(date, hrv, source_flags_json) VALUES (?,?,?)",
            (d, hrv, "{}"),
        )
    conn.commit()
    conn.close()

    from app.mcp_server import get_daily_metrics
    rows = get_daily_metrics("2025-01-01", "2025-01-02")
    assert len(rows) == 2
    assert rows[0]["date"] == "2025-01-01"
    assert rows[1]["date"] == "2025-01-02"


# ── get_suggested_workout ─────────────────────────────────────────────────────

def test_get_suggested_workout_none_when_absent():
    from app.mcp_server import get_suggested_workout
    result = get_suggested_workout("2025-01-01")
    assert result is None


def test_get_suggested_workout_returns_with_context():
    conn = sqlite3.connect(str(db_module.DB_PATH))
    conn.execute(
        "INSERT INTO suggested_workouts(date, source, workout_type, description, target_duration_min, target_intensity, fetched_at) "
        "VALUES (?,?,?,?,?,?,?)",
        ("2025-01-01", "garmin", "recovery", "Easy 30 min jog", 30.0, "low", utc_now()),
    )
    conn.execute(
        "INSERT INTO daily_metrics(date, training_readiness, hrv, stress_avg, acute_training_load, source_flags_json) VALUES (?,?,?,?,?,?)",
        ("2025-01-01", 68.0, 54.0, 32.0, 280.0, "{}"),
    )
    conn.commit()
    conn.close()

    from app.mcp_server import get_suggested_workout
    result = get_suggested_workout("2025-01-01")
    assert result is not None
    assert result["workout_type"] == "recovery"
    assert result["training_context"]["training_readiness"] == 68.0
    assert result["training_context"]["acute_training_load"] == 280.0
    assert "readiness" in result["training_context"]
    assert "label" in result["training_context"]["readiness"]


# ── source config ─────────────────────────────────────────────────────────────

def test_get_source_config_empty():
    from app.mcp_server import get_source_config
    result = get_source_config()
    assert "default_priority" in result
    assert result["overrides"] == {}


def test_set_source_preference():
    from app.mcp_server import set_source_preference, get_source_config
    result = set_source_preference("hrv", "google_health")
    assert "hrv" in result and "google_health" in result

    config = get_source_config()
    assert config["overrides"]["hrv"] == "google_health"


def test_set_source_preference_idempotent():
    from app.mcp_server import set_source_preference, get_source_config
    set_source_preference("hrv", "garmin")
    set_source_preference("hrv", "google_health")
    config = get_source_config()
    assert config["overrides"]["hrv"] == "google_health"


def test_set_source_preference_invalid_source():
    from app.mcp_server import set_source_preference
    result = set_source_preference("hrv", "oura")
    assert "Error" in result


# ── bearer token middleware ───────────────────────────────────────────────────

import asyncio

async def _call_middleware(middleware, path="/", token=None):
    responses = []
    scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "headers": [(b"authorization", f"Bearer {token}".encode())] if token else [],
    }
    async def receive(): pass
    async def send(msg): responses.append(msg)
    await middleware(scope, receive, send)
    return responses


def test_bearer_middleware_allows_valid_token(monkeypatch):
    from app.datasette_mount import _TokenMiddleware

    monkeypatch.setenv("MAINSPRING_PASSWORD", "secret123")

    allowed = []
    async def inner(scope, receive, send):
        allowed.append(True)

    mw = _TokenMiddleware(inner)
    responses = asyncio.run(_call_middleware(mw, token="secret123"))
    assert allowed == [True]
    assert responses == []


def test_bearer_middleware_rejects_wrong_token(monkeypatch):
    from app.datasette_mount import _TokenMiddleware

    monkeypatch.setenv("MAINSPRING_PASSWORD", "secret123")

    async def inner(scope, receive, send): pass

    mw = _TokenMiddleware(inner)
    responses = asyncio.run(_call_middleware(mw, token="wrongtoken"))
    statuses = [r["status"] for r in responses if "status" in r]
    assert 401 in statuses


def test_bearer_middleware_rejects_missing_token(monkeypatch):
    from app.datasette_mount import _TokenMiddleware

    monkeypatch.setenv("MAINSPRING_PASSWORD", "secret123")

    async def inner(scope, receive, send): pass

    mw = _TokenMiddleware(inner)
    responses = asyncio.run(_call_middleware(mw, token=None))
    statuses = [r["status"] for r in responses if "status" in r]
    assert 401 in statuses


# ── T3: log_weight and log_blood_pressure ────────────────────────────────────

def test_log_weight():
    from app.mcp_server import log_weight
    result = log_weight(kg=82.5, ts="2025-06-01T09:00:00+00:00")
    assert "82.5" in result

    # _renormalize_date runs synchronously, so daily_metrics should be updated
    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute("SELECT weight_kg FROM daily_metrics WHERE date='2025-06-01'").fetchone()
    conn.close()
    assert row is not None
    assert row[0] == 82.5


def test_log_blood_pressure():
    from app.mcp_server import log_blood_pressure
    result = log_blood_pressure(systolic=125, diastolic=82, pulse=68, ts="2025-06-01T08:00:00+00:00")
    assert "125" in result
    assert "82" in result
    assert "68" in result

    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute(
        "SELECT bp_systolic, bp_diastolic FROM daily_metrics WHERE date='2025-06-01'"
    ).fetchone()
    conn.close()
    assert row is not None
    assert row[0] == 125
    assert row[1] == 82


def test_log_rpe_validates_range():
    from app.mcp_server import log_rpe
    assert "Error" in log_rpe(rpe=11)
    assert "Error" in log_rpe(rpe=0)
    result = log_rpe(rpe=7, activity_type="running")
    assert "Error" not in result
    assert "7" in result


def test_log_hydration_stays_local_without_garmin_push():
    from unittest.mock import patch
    from app.mcp_server import log_hydration
    with patch("app.importers.garmin.push_hydration") as push:
        result = log_hydration(ml=500.0, ts="2025-06-01T09:00:00+00:00")
    push.assert_not_called()
    assert "500" in result

    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute("SELECT hydration_ml FROM daily_metrics WHERE date='2025-06-01'").fetchone()
    conn.close()
    assert row is not None
    assert row[0] == 500.0


def test_log_soreness_validates_range():
    from app.mcp_server import log_soreness
    assert "Error" in log_soreness(body_part="left calf", severity=11)
    assert "Error" in log_soreness(body_part="left calf", severity=0)
    result = log_soreness(body_part="left calf", severity=6, notes="tight", date="2025-06-01")
    assert "Error" not in result
    assert "left calf" in result
    assert "6" in result

    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute(
        "SELECT type, quantity, unit, description FROM manual_logs WHERE type='soreness'"
    ).fetchone()
    conn.close()
    assert row is not None
    assert row[1] == 6.0
    assert row[2] == "left calf"
    assert "tight" in row[3]


# ── T9: TZ boundary test for get_logs ────────────────────────────────────────

def test_get_logs_tz_boundary():
    """A log at 23:30 UTC on Jan 1 is on Jan 2 in Europe/Berlin (+1h in winter)."""
    from app.mcp_server import log_caffeine, get_logs
    # 2025-01-01T23:30 UTC = 2025-01-02T00:30 Europe/Berlin (UTC+1 in January)
    log_caffeine(description="late coffee", amount_mg=80, ts="2025-01-01T23:30:00+00:00")

    # In Europe/Berlin it is Jan 2, so Jan 1 query should be empty
    results_berlin_jan1 = get_logs("2025-01-01", "2025-01-01", tz="Europe/Berlin")
    assert len(results_berlin_jan1) == 0

    # In Europe/Berlin it is Jan 2
    results_berlin_jan2 = get_logs("2025-01-02", "2025-01-02", tz="Europe/Berlin")
    assert len(results_berlin_jan2) == 1

    # In UTC it is still Jan 1
    results_utc_jan1 = get_logs("2025-01-01", "2025-01-01", tz="UTC")
    assert len(results_utc_jan1) == 1


# ── T1: get_workout_context smoke test ───────────────────────────────────────

def test_get_workout_context():
    from app.mcp_server import get_workout_context
    from app.db import utc_now

    target_date = "2025-01-07"
    # Seed one week of daily_metrics
    conn = sqlite3.connect(str(db_module.DB_PATH))
    for i, d in enumerate([
        "2025-01-01", "2025-01-02", "2025-01-03",
        "2025-01-04", "2025-01-05", "2025-01-06", "2025-01-07",
    ]):
        conn.execute(
            """INSERT INTO daily_metrics(
                date, hrv, sleep_score, training_readiness,
                acute_training_load, chronic_training_load, source_flags_json
            ) VALUES (?,?,?,?,?,?,?)""",
            (d, 55.0 + i, 78.0, 68.0, 280.0, 310.0, "{}"),
        )
    # Add a suggested workout for the target date
    conn.execute(
        "INSERT INTO suggested_workouts(date, source, workout_type, description, "
        "target_duration_min, target_intensity, fetched_at) VALUES (?,?,?,?,?,?,?)",
        (target_date, "garmin", "base", "Easy 45 min jog", 45.0, "low", utc_now()),
    )
    conn.execute(
        "INSERT INTO hr_zones(date, source, zone, min_bpm, max_bpm) VALUES (?,?,?,?,?)",
        (target_date, "derived", 3, 126, 144),
    )
    conn.execute(
        "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) VALUES (?,?,?,?,?,?)",
        (f"{target_date}T08:00:00+00:00", "soreness", "left calf: 6/10", 6.0, "left calf", utc_now()),
    )
    conn.commit()
    conn.close()

    result = get_workout_context(date=target_date)
    assert result is not None
    assert "today" in result
    assert "week_progress" in result
    # training_readiness lives inside "today"
    assert result["today"]["training_readiness"] is not None
    assert isinstance(result["today"]["hrv"], (int, float))
    assert "readiness" in result["today"]
    assert result["today"]["readiness"]["score"] is not None
    assert result["today"]["hr_zones"] == [{"zone": 3, "min_bpm": 126, "max_bpm": 144}]
    assert len(result["recent_soreness"]) == 1
    assert result["recent_soreness"][0]["body_part"] == "left calf"
    assert result["recent_soreness"][0]["severity"] == 6.0


# ── training disruptions ─────────────────────────────────────────────────────

def test_add_disruption_validates_and_defaults_to_single_day():
    from app.mcp_server import add_disruption, list_disruptions
    assert "Error" in add_disruption("2026-12-18", "x", kind="vacation")
    assert "Error" in add_disruption("2026-12-18", "x", impact="none")
    assert "Error" in add_disruption("18/12/2026", "x")
    assert "Error" in add_disruption("2026-12-18", "x", end_date="2026-12-17")

    add_disruption("2999-12-18", "Flight ZRH→PHL", impact="no_training")
    add_disruption("2999-12-20", "Knee niggle", kind="injury", end_date="open")
    rows = list_disruptions()
    assert [(r["start_date"], r["end_date"], r["kind"], r["impact"]) for r in rows] == [
        ("2999-12-18", "2999-12-18", "travel", "no_training"),
        ("2999-12-20", None, "injury", "reduced"),
    ]


def test_list_disruptions_hides_past_unless_asked():
    from app.mcp_server import add_disruption, list_disruptions
    add_disruption("2000-01-01", "old trip", end_date="2000-01-03")
    add_disruption("2000-01-01", "ongoing injury", kind="injury", end_date="open")
    assert [r["description"] for r in list_disruptions()] == ["ongoing injury"]
    assert len(list_disruptions(include_past=True)) == 2


def test_amend_and_delete_disruption():
    from app.mcp_server import add_disruption, amend_disruption, delete_disruption, list_disruptions
    add_disruption("2999-01-01", "injury", kind="injury", end_date="open")
    did = list_disruptions()[0]["id"]
    assert "Error" in amend_disruption(did, end_date="2998-12-31")
    assert "Error" in amend_disruption(999, impact="reduced")
    assert "Updated" in amend_disruption(did, end_date="2999-01-10", impact="schedule_only")
    row = list_disruptions()[0]
    assert (row["end_date"], row["impact"], row["description"]) == ("2999-01-10", "schedule_only", "injury")
    assert "Updated" in amend_disruption(did, end_date="open")
    assert list_disruptions()[0]["end_date"] is None
    assert "Deleted" in delete_disruption(did)
    assert list_disruptions(include_past=True) == []
    assert "No disruption" in delete_disruption(did)


def test_amend_disruption_start_shifts_dated_end():
    from app.mcp_server import add_disruption, amend_disruption, list_disruptions
    add_disruption("2999-12-18", "flight")
    add_disruption("2999-12-20", "trip", end_date="2999-12-23")
    add_disruption("2999-12-21", "injury", kind="injury", end_date="open")
    ids = {r["description"]: r["id"] for r in list_disruptions()}
    assert "Updated" in amend_disruption(ids["flight"], start_date="2999-12-19")
    assert "Updated" in amend_disruption(ids["trip"], start_date="2999-12-18")
    assert "Updated" in amend_disruption(ids["injury"], start_date="2999-12-25")
    got = {r["description"]: (r["start_date"], r["end_date"]) for r in list_disruptions()}
    assert got == {"flight": ("2999-12-19", "2999-12-19"),
                   "trip": ("2999-12-18", "2999-12-21"),
                   "injury": ("2999-12-25", None)}
    # an explicit end_date still wins
    assert "Updated" in amend_disruption(ids["flight"], start_date="2999-12-20", end_date="2999-12-22")
    assert [r for r in list_disruptions() if r["id"] == ids["flight"]][0]["end_date"] == "2999-12-22"


def test_add_disruption_is_idempotent_on_retry():
    from app.mcp_server import add_disruption, list_disruptions
    first = add_disruption("2999-12-18", "flight", impact="no_training")
    again = add_disruption("2999-12-18", "flight", impact="no_training")
    assert "Added" in first and "already exists" in again
    assert len(list_disruptions()) == 1


def test_list_disruptions_uses_home_tz_today(monkeypatch):
    import app.mcp_server as m
    from datetime import datetime as real_dt, timezone as tz_
    # 01:00 UTC on Dec 19 is still Dec 18 in Philadelphia
    class FakeDT(real_dt):
        @classmethod
        def now(cls, tz=None):
            return real_dt(2026, 12, 19, 1, 0, tzinfo=tz_.utc).astimezone(tz)
    monkeypatch.setattr(m, "datetime", FakeDT)
    monkeypatch.setenv("HOME_TZ", "America/New_York")
    m.add_disruption("2026-12-18", "flight")
    assert [r["description"] for r in m.list_disruptions()] == ["flight"]
    monkeypatch.setenv("HOME_TZ", "UTC")
    assert m.list_disruptions() == []


def test_workout_context_buckets_disruptions_and_ignores_them_as_events():
    from app.mcp_server import add_disruption, get_workout_context
    d = "2026-12-15"
    add_disruption("2026-12-10", "returned from trip", end_date="2026-12-12")  # recent (3 days)
    add_disruption("2026-12-01", "too old", end_date="2026-12-11")             # 4 days ago: out
    add_disruption("2026-12-14", "work crunch", kind="work", impact="schedule_only",
                   end_date="2026-12-16")                                      # active, day 2
    add_disruption("2026-12-18", "Flight ZRH→PHL", impact="no_training")       # upcoming
    add_disruption("2026-12-30", "too far ahead")                              # 15 days: out
    ctx = get_workout_context(date=d)
    dis = ctx["disruptions"]
    assert [(x["description"], x["day_of"]) for x in dis["active"]] == [("work crunch", 2)]
    assert [(x["description"], x["days_until"]) for x in dis["upcoming"]] == [("Flight ZRH→PHL", 3)]
    assert [(x["description"], x["days_since_end"]) for x in dis["recent"]] == [("returned from trip", 3)]
    # a trip is never the next goal event
    assert ctx.get("next_event") is None


def test_add_training_event_rejects_unknown_types():
    from app.mcp_server import add_training_event
    out = add_training_event("2026-12-18", "travel", "Flight")
    assert "Error" in out and "add_disruption" in out
    assert "Error" in add_training_event("not-a-date", "marathon", "Berlin")
    assert "Added" in add_training_event("2027-09-26", "marathon", "Berlin")


def test_log_energy_validates_and_stores_ordinal_level():
    from app.mcp_server import log_energy
    assert "Error" in log_energy(0)
    result = log_energy(4, ts="2025-01-01T13:00:00+00:00", note="focused")
    assert "4/5" in result
    conn = sqlite3.connect(str(db_module.DB_PATH))
    row = conn.execute("SELECT type, quantity, unit, description FROM manual_logs").fetchone()
    conn.close()
    assert row == ("energy", 4.0, "/5", "focused")


# ── tool_call_log instrumentation ─────────────────────────────────────────────

async def _wait_for_row(sql: str, timeout: float = 3.0):
    """The call log is written fire-and-forget off the event loop, so it lands
    shortly after the tool returns rather than before."""
    import asyncio
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        conn = sqlite3.connect(str(db_module.DB_PATH))
        try:
            row = conn.execute(sql).fetchone()
        finally:
            conn.close()
        if row or asyncio.get_running_loop().time() > deadline:
            return row
        await asyncio.sleep(0.05)


async def test_tool_call_logging_records_successful_call():
    from app.mcp_server import mcp
    await mcp._tool_manager.call_tool("get_source_config", {})

    row = await _wait_for_row(
        "SELECT tool, outcome, error, duration_ms FROM tool_call_log WHERE tool='get_source_config'"
    )
    assert row is not None
    assert row[0] == "get_source_config"
    assert row[1] == "ok"
    assert row[2] is None
    assert row[3] >= 0


async def test_tool_call_logging_records_exception_and_still_raises():
    from mcp.server.fastmcp.exceptions import ToolError
    from app.mcp_server import mcp

    with pytest.raises(ToolError):
        await mcp._tool_manager.call_tool("not_a_real_tool", {})

    row = await _wait_for_row(
        "SELECT tool, outcome, error FROM tool_call_log WHERE tool='not_a_real_tool'"
    )
    assert row is not None
    assert row[1] == "error"
    assert "not_a_real_tool" in row[2] or "Unknown tool" in row[2]



def test_log_meal_rejects_unitless_macros():
    from app.mcp_server import log_meal, get_logs
    assert log_meal(description="steak", estimated_macros={"protein": 40}).startswith("Error")
    assert log_meal(description="steak", estimated_macros={"protein_g": "40g"}).startswith("Error")
    assert log_meal(description="steak", estimated_macros={"protein_g": -1}).startswith("Error")
    assert get_logs(start_date=str(date.today()), end_date=str(date.today())) == []  # nothing stored


def test_log_caffeine_requires_amount():
    from app.mcp_server import log_caffeine, get_logs
    assert log_caffeine(description="coffee").startswith("Error")
    assert log_caffeine(description="coffee", amount_mg=0).startswith("Error")
    assert get_logs(start_date=str(date.today()), end_date=str(date.today())) == []


def test_amend_log_rejects_wrong_unit_and_unitless_macros():
    from app.mcp_server import log_caffeine, log_meal, amend_log, get_logs
    log_caffeine(description="espresso", amount_mg=65.0, ts="2025-01-01T07:30:00+00:00")
    caf_id = get_logs(start_date="2025-01-01", end_date="2025-01-01")[0]["id"]
    assert amend_log(log_id=caf_id, quantity=2, unit="cups").startswith("Error")
    assert get_logs(start_date="2025-01-01", end_date="2025-01-01")[0]["quantity"] == 65.0
    assert amend_log(log_id=caf_id, quantity=130.0, unit="mg").startswith("Amended")

    log_meal(description="oats")
    meal_id = get_logs(start_date=str(date.today()), end_date=str(date.today()))[0]["id"]
    assert amend_log(log_id=meal_id, estimated_macros={"carbs": 50}).startswith("Error")


# ── claim_daily_recommendation ────────────────────────────────────────────────

def test_claim_daily_recommendation_only_once():
    from app.mcp_server import claim_daily_recommendation
    first = claim_daily_recommendation(date="2026-11-02")
    second = claim_daily_recommendation(date="2026-11-02")
    assert first["claimed"] is True and first["token"]
    assert second["claimed"] is False
    assert "token" not in second  # a non-owner never learns the owner's token
    assert second["claimed_at"] == first["claimed_at"] and second["status"] == "in_progress"
    # A different kind or day is independent.
    assert claim_daily_recommendation(date="2026-11-03")["claimed"] is True
    assert claim_daily_recommendation(date="2026-11-02", kind="weekly_review")["claimed"] is True


def test_claim_daily_recommendation_concurrent_callers():
    from concurrent.futures import ThreadPoolExecutor
    from app.mcp_server import claim_daily_recommendation
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: claim_daily_recommendation(date="2026-11-04"), range(8)))
    assert sum(r["claimed"] for r in results) == 1


def test_release_daily_recommendation_allows_retry():
    from app.mcp_server import claim_daily_recommendation, release_daily_recommendation
    c = claim_daily_recommendation(date="2026-11-05")
    assert c["claimed"] is True
    release_daily_recommendation(c["token"], date="2026-11-05")
    assert claim_daily_recommendation(date="2026-11-05")["claimed"] is True


def test_release_with_wrong_token_changes_nothing():
    from app.mcp_server import claim_daily_recommendation, release_daily_recommendation
    c = claim_daily_recommendation(date="2026-11-06")
    assert "No open" in release_daily_recommendation("not-the-token", date="2026-11-06")
    assert claim_daily_recommendation(date="2026-11-06")["claimed"] is False
    assert "Released" in release_daily_recommendation(c["token"], date="2026-11-06")


def test_expired_claim_can_be_taken_over_and_old_owner_is_locked_out():
    from app.mcp_server import (claim_daily_recommendation, complete_daily_recommendation,
                                release_daily_recommendation)
    dead = claim_daily_recommendation(date="2026-11-07", lease_minutes=0)  # lease already over
    taker = claim_daily_recommendation(date="2026-11-07")
    assert taker["claimed"] is True and taker["reclaimed"] is True
    assert taker["token"] != dead["token"]
    # The first run wakes up late: its release/complete must not touch the new owner's claim.
    assert "No open" in release_daily_recommendation(dead["token"], date="2026-11-07")
    assert "No open" in complete_daily_recommendation(dead["token"], date="2026-11-07")
    assert claim_daily_recommendation(date="2026-11-07")["claimed"] is False


def test_live_lease_is_not_taken_over():
    from app.mcp_server import claim_daily_recommendation
    assert claim_daily_recommendation(date="2026-11-08", lease_minutes=30)["claimed"] is True
    assert claim_daily_recommendation(date="2026-11-08")["claimed"] is False


def test_completed_claim_never_expires():
    from app.mcp_server import claim_daily_recommendation, complete_daily_recommendation, release_daily_recommendation
    c = claim_daily_recommendation(date="2026-11-09", lease_minutes=0)
    assert "Completed" in complete_daily_recommendation(c["token"], date="2026-11-09")
    again = claim_daily_recommendation(date="2026-11-09")
    assert again["claimed"] is False and again["status"] == "done"
    assert "No open" in release_daily_recommendation(c["token"], date="2026-11-09")


def test_concurrent_takeover_of_expired_claim_has_one_winner():
    from concurrent.futures import ThreadPoolExecutor
    from app.mcp_server import claim_daily_recommendation
    claim_daily_recommendation(date="2026-11-10", lease_minutes=0)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: claim_daily_recommendation(date="2026-11-10"), range(8)))
    assert sum(r["claimed"] for r in results) == 1


def test_workout_context_reports_zone_source_and_checks():
    from app.mcp_server import get_workout_context
    conn = sqlite3.connect(str(db_module.DB_PATH))
    conn.execute("INSERT INTO daily_metrics(date, hrv, source_flags_json) VALUES ('2026-10-12', 33, '{}')")
    conn.execute("INSERT INTO activities(date, start_time, type, garmin_activity_id) "
                 "VALUES ('2026-10-11','2026-10-11T08:00:00Z','running','a1')")
    for z, lo in {1: 95, 2: 111, 3: 127, 4: 143, 5: 161}.items():
        conn.execute("INSERT INTO activity_hr_zones(activity_id, zone, seconds, low_bpm) VALUES ('a1',?,60,?)", (z, lo))
    conn.commit()
    from app.normalize import _rebuild_hr_zones
    _rebuild_hr_zones(conn, "2026-10-12", 171)
    conn.commit()
    conn.close()
    result = get_workout_context(date="2026-10-12")
    assert result["today"]["hr_zones_source"] == "garmin"
    z2 = next(z for z in result["today"]["hr_zones"] if z["zone"] == 2)
    assert (z2["min_bpm"], z2["max_bpm"]) == (111, 126)


# ── routine instructions ─────────────────────────────────────────────────────

def test_get_routine_instructions_returns_text_and_version():
    from app.mcp_server import get_routine_instructions
    r = get_routine_instructions("daily_workout")
    assert "claim_daily_recommendation" in r["instructions"]
    assert len(r["version"]) == 12


def test_get_routine_instructions_rejects_unknown_and_traversal():
    from app.mcp_server import get_routine_instructions
    for name in ("nope", "../schema", "daily_workout.md"):
        r = get_routine_instructions(name)
        assert "error" in r and "daily_workout" in r["available"]


def test_routines_reference_only_real_mainspring_tools():
    """Every `Mainspring:<tool>` a routine names must exist, so renaming a tool can't
    silently break a routine."""
    import re
    from app.mcp_server import ROUTINES_DIR, mcp
    tools = set(mcp._tool_manager._tools)
    for path in ROUTINES_DIR.glob("*.md"):
        referenced = set(re.findall(r"Mainspring:([a-z_]+)", path.read_text()))
        assert referenced, path
        assert referenced <= tools, (path.name, referenced - tools)


def test_routines_reference_real_workout_context_fields():
    from app.mcp_server import ROUTINES_DIR
    import inspect
    import app.mcp_server as m
    src = inspect.getsource(m)
    text = (ROUTINES_DIR / "daily_workout.md").read_text()
    for field in ("hr_zones_source", "consistency_checks", "hr_zones", "illness_risk"):
        assert field in text and f'"{field}"' in src


def test_routines_contain_no_personal_details():
    """The repo is public: routines get recipient/home details from the routine's own
    prompt, never from this file."""
    import re
    from app.mcp_server import ROUTINES_DIR
    for path in ROUTINES_DIR.glob("*.md"):
        text = path.read_text()
        assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text), path.name
        # Concrete personal numbers: HR bpm ranges, per-km paces, ISO dates, coordinates.
        assert not re.search(r"\b\d{2,3}\s*[–-]\s*\d{3}\s*bpm", text), path.name
        assert not re.search(r"\b\d:\d{2}\s*/\s*km", text), path.name
        assert not re.search(r"\b20\d{2}-\d{2}-\d{2}\b", text), path.name
        assert not re.search(r"-?\d{1,3}\.\d{3,},\s*-?\d{1,3}\.\d{3,}", text), path.name
        assert not re.search(r"https?://", text), path.name


def test_legacy_claims_without_lease_columns_become_reclaimable(tmp_path):
    """A recommendation_claims table from before leases (no token/expiry columns) must
    migrate to rows that a new run can take over, not ones that stay locked forever."""
    import app.db as dbm
    path = tmp_path / "legacy.db"
    dbm.init_db(path)
    conn = sqlite3.connect(str(path))
    conn.execute("DROP TABLE recommendation_claims")
    conn.execute("CREATE TABLE recommendation_claims (date TEXT NOT NULL, kind TEXT NOT NULL, "
                 "claimed_at TEXT NOT NULL, note TEXT, PRIMARY KEY (date, kind))")
    conn.execute("INSERT INTO recommendation_claims VALUES ('2026-11-01','daily_workout','2026-11-01T07:00:00+00:00',NULL)")
    conn.commit()
    dbm._add_missing_columns(conn)
    row = conn.execute("SELECT token, lease_expires_at, completed_at FROM recommendation_claims").fetchone()
    assert row == (None, "2026-11-01T07:00:00+00:00", None)
    conn.close()


def test_release_rearms_morning_webhook(monkeypatch):
    from app.mcp_server import claim_daily_recommendation, release_daily_recommendation
    from app.db import db
    monkeypatch.setenv("MORNING_WEBHOOK_REARM_UNTIL_HOUR", "24")
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO morning_webhooks(date, sent_at) VALUES ('2026-11-11','x')")
    c = claim_daily_recommendation(date="2026-11-11")
    release_daily_recommendation("wrong-token", date="2026-11-11")
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM morning_webhooks WHERE date='2026-11-11'").fetchone()[0] == 1
    release_daily_recommendation(c["token"], date="2026-11-11")
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM morning_webhooks WHERE date='2026-11-11'").fetchone()[0] == 0


def test_release_after_cutoff_does_not_rearm(monkeypatch):
    from app.mcp_server import claim_daily_recommendation, release_daily_recommendation
    from app.db import db
    monkeypatch.setenv("MORNING_WEBHOOK_REARM_UNTIL_HOUR", "0")
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO morning_webhooks(date, sent_at) VALUES ('2026-11-12','x')")
    c = claim_daily_recommendation(date="2026-11-12")
    release_daily_recommendation(c["token"], date="2026-11-12")
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM morning_webhooks WHERE date='2026-11-12'").fetchone()[0] == 1
