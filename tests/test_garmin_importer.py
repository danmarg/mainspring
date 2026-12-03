"""
Tests for the Garmin importer — uses a mock client so no real credentials needed.
Verifies: raw payload storage, metric parsing, activity upsert, graceful no-op.
"""

import json
import os
import sqlite3
from unittest.mock import MagicMock, patch

import pytest

import app.db as db_module
from app.db import init_db, utc_now
from app.importers.garmin import (
    _compute_decoupling,
    _fetch_and_store_hr_zones,
    _parse_blood_pressure,
    _parse_body_battery,
    _parse_body_composition,
    _parse_ftp,
    _parse_hr_zones,
    _parse_hrv,
    _parse_hydration,
    _parse_lactate_threshold,
    _parse_sleep,
    _parse_splits,
    _parse_stats,
    _parse_stress,
    _parse_training_readiness,
    _parse_training_status,
    _upsert_activity,
    push_blood_pressure,
    push_hydration,
    push_pending_manual_logs,
    push_weight,
    run_import,
)


@pytest.fixture
def tmp_db(tmp_path):
    path = tmp_path / "test.db"
    orig = db_module.DB_PATH
    db_module.DB_PATH = path
    init_db(path)
    from app.db import get_connection
    conn = get_connection(path)
    yield conn
    conn.close()
    db_module.DB_PATH = orig


# ── unit tests for parsers ──────────────────────────────────────────────────

def test_parse_stats(tmp_db):
    data = {"restingHeartRate": 52, "totalSteps": 9000, "totalKilocalories": 2100}
    rows = _parse_stats(tmp_db, "2025-01-01", data)
    assert rows == 3
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='resting_hr'"
    ).fetchone()
    assert row[0] == 52.0


def test_parse_stats_max_hr(tmp_db):
    data = {"restingHeartRate": 52, "maxHeartRate": 178}
    rows = _parse_stats(tmp_db, "2025-01-01", data)
    assert rows == 2
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='max_hr'"
    ).fetchone()
    assert row[0] == 178.0


def test_parse_hrv(tmp_db):
    data = {"hrvSummary": {"lastNight": 48, "status": "BALANCED"}}
    rows = _parse_hrv(tmp_db, "2025-01-01", data)
    assert rows >= 1
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='hrv'"
    ).fetchone()
    assert row[0] == 48.0


def test_parse_sleep(tmp_db):
    # sleepEndTimestampLocal: datetime(2025,1,1,7,30,0) treated as UTC epoch
    # = 1735716600 seconds = 1735716600000 ms → wake_hour = 7.5
    WAKE_TS_MS = 1735716600000
    data = {
        "dailySleepDTO": {
            "sleepScores": {"overall": {"value": 75}},
            "sleepTimeSeconds": 27000,
            "deepSleepSeconds": 5400,
            "remSleepSeconds": 7200,
            "lightSleepSeconds": 14400,
            "sleepEndTimestampLocal": WAKE_TS_MS,
        }
    }
    rows = _parse_sleep(tmp_db, "2025-01-01", data)
    assert rows >= 5
    score = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='sleep_score'"
    ).fetchone()
    assert score[0] == 75.0
    dur = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='sleep_duration_min'"
    ).fetchone()
    assert abs(dur[0] - 450.0) < 0.01
    wake = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='sleep_wake_hour'"
    ).fetchone()
    assert wake is not None
    assert abs(wake[0] - 7.5) < 0.01


def test_parse_sleep_respiration_and_skin_temp(tmp_db):
    data = {
        "dailySleepDTO": {
            "sleepTimeSeconds": 27000,
            "avgSleepRespirationValue": 13.8,
        },
        "skinTempDataDTOList": [
            {"skinTempCelsius": 0.2},
            {"skinTempCelsius": 0.4},
        ],
    }
    rows = _parse_sleep(tmp_db, "2025-01-01", data)
    assert rows >= 3
    resp = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='sleep_breathing_rate'"
    ).fetchone()
    assert resp[0] == 13.8
    temp = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='skin_temp_deviation'"
    ).fetchone()
    assert abs(temp[0] - 0.3) < 0.01


def test_parse_sleep_need(tmp_db):
    # Shape from a real get_sleep_data payload.
    data = {
        "dailySleepDTO": {
            "sleepTimeSeconds": 30000,
            "sleepNeed": {"calendarDate": "2025-01-01", "baseline": 470, "actual": 530,
                          "feedback": "HIGHLY_INCREASED"},
            "nextSleepNeed": {"calendarDate": "2025-01-02", "baseline": 470, "actual": 490},
        },
    }
    _parse_sleep(tmp_db, "2025-01-01", data)
    got = dict(tmp_db.execute(
        "SELECT metric, value FROM raw_daily_metrics WHERE metric LIKE 'sleep_need%'"
    ).fetchall())
    assert got == {"sleep_need_min": 530.0, "sleep_need_next_min": 490.0,
                   "sleep_need_baseline_min": 470.0}
    # nextSleepNeed lands on the payload's date, never on a future-dated row.
    assert tmp_db.execute(
        "SELECT COUNT(*) FROM raw_daily_metrics WHERE date != '2025-01-01'"
    ).fetchone()[0] == 0


def test_parse_sleep_without_sleep_need(tmp_db):
    # Older devices / payloads have no sleepNeed: nothing written, nothing breaks.
    _parse_sleep(tmp_db, "2025-01-01", {"dailySleepDTO": {"sleepTimeSeconds": 30000}})
    assert tmp_db.execute(
        "SELECT COUNT(*) FROM raw_daily_metrics WHERE metric LIKE 'sleep_need%'"
    ).fetchone()[0] == 0


def test_parse_stress(tmp_db):
    data = {"avgStressLevel": 35, "maxStressLevel": 72}
    rows = _parse_stress(tmp_db, "2025-01-01", data)
    assert rows == 2


def test_parse_body_battery(tmp_db):
    data = [{"charged": 85, "drained": 20, "date": "2025-01-01"}]
    rows = _parse_body_battery(tmp_db, "2025-01-01", data)
    assert rows == 2
    high = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='body_battery_high'"
    ).fetchone()
    assert high[0] == 85.0


def test_parse_training_readiness(tmp_db):
    data = [{"score": 68, "trainingReadinessScore": 68}]
    rows = _parse_training_readiness(tmp_db, "2025-01-01", data)
    assert rows == 1


def test_parse_training_readiness_recovery_time(tmp_db):
    data = [{"score": 68, "recoveryTime": 22}]
    rows = _parse_training_readiness(tmp_db, "2025-01-01", data)
    assert rows == 2
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='recovery_hours'"
    ).fetchone()
    assert row[0] == 22.0


def test_parse_hydration(tmp_db):
    rows = _parse_hydration(tmp_db, "2025-01-01", {"valueInML": 2200.0})
    assert rows == 1
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='hydration_ml'"
    ).fetchone()
    assert row[0] == 2200.0


def test_parse_lactate_threshold(tmp_db):
    data = {"speed_and_heart_rate": {"speed": 3.5, "heartRate": 168}}
    rows = _parse_lactate_threshold(tmp_db, "2025-01-01", data)
    assert rows == 2
    hr = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='lactate_threshold_hr'"
    ).fetchone()
    assert hr[0] == 168.0
    pace = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='lactate_threshold_pace_min_per_km'"
    ).fetchone()
    assert abs(pace[0] - (1000 / 3.5 / 60)) < 0.01


def test_parse_ftp(tmp_db):
    rows = _parse_ftp(tmp_db, "2025-01-01", {"functionalThresholdPower": 245})
    assert rows == 1
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='ftp_watts'"
    ).fetchone()
    assert row[0] == 245.0


def test_push_hydration_not_configured(monkeypatch):
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    monkeypatch.delenv("GARMIN_EMAIL", raising=False)
    monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
    assert push_hydration(2000.0) is False


def test_push_hydration_calls_client(monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", "fake")
    mock_client = MagicMock()
    with patch("app.importers.garmin._client", return_value=mock_client):
        result = push_hydration(2000.0, "2025-06-01T09:00:00+00:00")
    assert result is True
    mock_client.add_hydration_data.assert_called_once()


def test_push_pending_manual_logs_not_configured(monkeypatch, tmp_db):
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    monkeypatch.delenv("GARMIN_EMAIL", raising=False)
    monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
    tmp_db.execute(
        "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) "
        "VALUES ('2025-06-01T09:00:00+00:00', 'hydration', '500ml', 500.0, 'ml', ?)",
        (utc_now(),),
    )
    tmp_db.commit()
    assert push_pending_manual_logs(tmp_db) == 0


def test_push_pending_manual_logs_pushes_and_marks_synced(monkeypatch, tmp_db):
    monkeypatch.setenv("GARMINTOKENS", "fake")
    mock_client = MagicMock()
    tmp_db.execute(
        "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) "
        "VALUES ('2025-06-01T09:00:00+00:00', 'hydration', '500ml', 500.0, 'ml', ?)",
        (utc_now(),),
    )
    tmp_db.execute(
        "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) "
        "VALUES ('2025-06-01T09:00:00+00:00', 'weight', '82.5kg', 82.5, 'kg', ?)",
        (utc_now(),),
    )
    tmp_db.execute(
        "INSERT INTO manual_logs(ts, type, description, quantity, unit, estimated_macros_json, created_at) "
        "VALUES ('2025-06-01T09:00:00+00:00', 'blood_pressure', '120/80', 120, 'mmHg', ?, ?)",
        (json.dumps({"systolic": 120, "diastolic": 80, "pulse": 65}), utc_now()),
    )
    tmp_db.commit()
    with patch("app.importers.garmin._client", return_value=mock_client):
        pushed = push_pending_manual_logs(tmp_db)
    assert pushed == 3
    mock_client.add_hydration_data.assert_called_once()
    mock_client.add_weigh_in.assert_called_once()
    mock_client.set_blood_pressure.assert_called_once()
    remaining = tmp_db.execute(
        "SELECT COUNT(*) FROM manual_logs WHERE garmin_synced_at IS NULL"
    ).fetchone()[0]
    assert remaining == 0


def test_push_pending_manual_logs_leaves_failed_rows_pending(monkeypatch, tmp_db):
    monkeypatch.setenv("GARMINTOKENS", "fake")
    monkeypatch.setattr("app.importers.garmin.time.sleep", lambda _: None)
    mock_client = MagicMock()
    mock_client.add_hydration_data.side_effect = Exception("boom")
    tmp_db.execute(
        "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) "
        "VALUES ('2025-06-01T09:00:00+00:00', 'hydration', '500ml', 500.0, 'ml', ?)",
        (utc_now(),),
    )
    tmp_db.commit()
    with patch("app.importers.garmin._client", return_value=mock_client):
        pushed = push_pending_manual_logs(tmp_db)
    assert pushed == 0
    remaining = tmp_db.execute(
        "SELECT COUNT(*) FROM manual_logs WHERE garmin_synced_at IS NULL"
    ).fetchone()[0]
    assert remaining == 1


def test_parse_training_status_vo2max(tmp_db):
    data = {
        "mostRecentVO2Max": {
            "generic": {
                "vo2MaxPreciseValue": 52.3,
                "vo2MaxValue": 52.0,
            }
        },
        "mostRecentTrainingLoadBalance": {
            "metricsTrainingLoadBalanceDTOMap": {
                "123": {
                    "primaryTrainingDevice": True,
                    "monthlyLoadAerobicLow": 800.0,
                    "monthlyLoadAerobicHigh": 400.0,
                    "monthlyLoadAnaerobic": 100.0,
                }
            }
        },
        "mostRecentTrainingStatus": {
            "latestTrainingStatusData": {
                "123": {
                    "primaryTrainingDevice": True,
                    "acuteTrainingLoadDTO": {
                        "dailyTrainingLoadAcute": 450,
                        "dailyTrainingLoadChronic": 520,
                    },
                }
            }
        },
    }
    rows = _parse_training_status(tmp_db, "2025-01-01", data)
    assert rows >= 6
    vo2 = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='vo2max'"
    ).fetchone()
    assert vo2[0] == 52.3
    load = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='monthly_load_aerobic_low'"
    ).fetchone()
    assert load[0] == 800.0
    atl = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='atl'"
    ).fetchone()
    assert atl[0] == 450.0
    ctl = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='ctl'"
    ).fetchone()
    assert ctl[0] == 520.0


def test_parse_body_composition_kg(tmp_db):
    data = {"dateWeightList": [{"weight": 72.5}]}
    rows = _parse_body_composition(tmp_db, "2025-01-01", data)
    assert rows == 1
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='weight_kg'"
    ).fetchone()
    assert row[0] == 72.5


def test_parse_body_composition_grams(tmp_db):
    data = {"dateWeightList": [{"weight": 72500}]}
    rows = _parse_body_composition(tmp_db, "2025-01-01", data)
    assert rows == 1
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='weight_kg'"
    ).fetchone()
    assert row[0] == 72.5


def test_parse_body_composition_empty(tmp_db):
    assert _parse_body_composition(tmp_db, "2025-01-01", {}) == 0


def test_parse_blood_pressure_flat(tmp_db):
    data = {"systolic": 118, "diastolic": 76, "pulse": 62}
    rows = _parse_blood_pressure(tmp_db, "2025-01-01", data)
    assert rows == 3
    row = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='bp_systolic'"
    ).fetchone()
    assert row[0] == 118.0


def test_parse_blood_pressure_summaries(tmp_db):
    data = {
        "measurementSummaries": [
            {
                "systolicSummary": {"average": 120},
                "diastolicSummary": {"average": 80},
                "pulseSummary": {"average": 65},
            }
        ]
    }
    rows = _parse_blood_pressure(tmp_db, "2025-01-01", data)
    assert rows == 3
    dia = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE date='2025-01-01' AND metric='bp_diastolic'"
    ).fetchone()
    assert dia[0] == 80.0


def test_parse_blood_pressure_partial_is_dropped(tmp_db):
    data = {"systolic": 118}
    assert _parse_blood_pressure(tmp_db, "2025-01-01", data) == 0


def test_upsert_activity(tmp_db):
    activity = {
        "activityId": "123456789",
        "startTimeLocal": "2025-01-01T07:30:00",
        "activityType": {"typeKey": "running"},
        "duration": 3600,
        "distance": 10000.0,
        "averageHR": 148,
        "maxHR": 172,
        "aerobicTrainingEffect": 3.5,
        "calories": 650,
    }
    assert _upsert_activity(tmp_db, activity)
    tmp_db.commit()
    row = tmp_db.execute(
        "SELECT type, duration_s, avg_hr FROM garmin_activities WHERE activity_id='123456789'"
    ).fetchone()
    assert row[0] == "running"
    assert row[1] == 3600
    assert row[2] == 148


def test_upsert_activity_idempotent(tmp_db):
    activity = {
        "activityId": "111",
        "startTimeLocal": "2025-01-01T08:00:00",
        "activityType": {"typeKey": "cycling"},
        "duration": 1800,
        "distance": 30000.0,
        "averageHR": 155,
        "calories": 500,
    }
    _upsert_activity(tmp_db, activity)
    tmp_db.commit()
    activity["averageHR"] = 160
    _upsert_activity(tmp_db, activity)
    tmp_db.commit()
    rows = tmp_db.execute(
        "SELECT avg_hr FROM garmin_activities WHERE activity_id='111'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == 160


# ── integration test: run_import with mock client ──────────────────────────

MOCK_STATS = {"restingHeartRate": 55, "totalSteps": 8500, "totalKilocalories": 2200}
MOCK_HRV = {"hrvSummary": {"lastNight": 52}}
MOCK_SLEEP = {
    "dailySleepDTO": {
        "sleepScores": {"overall": {"value": 80}},
        "sleepTimeSeconds": 28800,
        "deepSleepSeconds": 5400,
        "remSleepSeconds": 7200,
        "lightSleepSeconds": 16200,
    }
}
MOCK_STRESS = {"avgStressLevel": 28, "maxStressLevel": 65}
MOCK_READINESS = [{"score": 72}]
MOCK_TRAINING = {"latestVO2Max": 51.0}
MOCK_BODY_BATTERY = [{"date": "2025-01-01", "charged": 90, "drained": 15}]
MOCK_SPO2 = {"averageSpO2": 96.5}
MOCK_RESPIRATION = {"avgBreathingRate": 14.2}
MOCK_INTENSITY = {"moderateIntensityMinutes": 20, "vigorousIntensityMinutes": 15}
MOCK_HEART_RATES = {"heartRateValues": [[1735714800000, 58], [1735714920000, 60]]}
MOCK_WEIGH_INS = {"dateWeightList": [{"weight": 74.2}]}
MOCK_BLOOD_PRESSURE = {"systolic": 122, "diastolic": 78, "pulse": 60}
MOCK_HYDRATION = {"valueInML": 1800.0}
MOCK_LACTATE_THRESHOLD = {
    "speed_and_heart_rate": {"speed": 3.5, "heartRate": 168},
    "power": {},
}
MOCK_FTP = {"functionalThresholdPower": 245}
MOCK_ACTIVITIES = [
    {
        "activityId": "999",
        "startTimeLocal": "2025-01-01T07:00:00",
        "activityType": {"typeKey": "running"},
        "duration": 2700,
        "distance": 7500.0,
        "averageHR": 142,
        "calories": 420,
    }
]


def _make_mock_client():
    client = MagicMock()
    client.get_stats.return_value = MOCK_STATS
    client.get_hrv_data.return_value = MOCK_HRV
    client.get_sleep_data.return_value = MOCK_SLEEP
    client.get_stress_data.return_value = MOCK_STRESS
    client.get_training_readiness.return_value = MOCK_READINESS
    client.get_training_status.return_value = MOCK_TRAINING
    client.get_body_battery.return_value = MOCK_BODY_BATTERY
    client.get_activities_by_date.return_value = MOCK_ACTIVITIES
    client.get_spo2_data.return_value = MOCK_SPO2
    client.get_respiration_data.return_value = MOCK_RESPIRATION
    client.get_intensity_minutes_data.return_value = MOCK_INTENSITY
    client.get_heart_rates.return_value = MOCK_HEART_RATES
    client.get_daily_weigh_ins.return_value = MOCK_WEIGH_INS
    client.get_blood_pressure.return_value = MOCK_BLOOD_PRESSURE
    client.get_hydration_data.return_value = MOCK_HYDRATION
    client.get_lactate_threshold.return_value = MOCK_LACTATE_THRESHOLD
    client.get_cycling_ftp.return_value = MOCK_FTP
    client.get_activity_splits.return_value = {
        "lapDTOs": [
            {"distance": 1000.0, "duration": 300, "averageHR": 135},
            {"distance": 1000.0, "duration": 300, "averageHR": 138},
            {"distance": 1000.0, "duration": 300, "averageHR": 140},
            {"distance": 1000.0, "duration": 300, "averageHR": 145},
            {"distance": 1000.0, "duration": 300, "averageHR": 148},
            {"distance": 1000.0, "duration": 300, "averageHR": 150},
        ]
    }
    client.get_activity_hr_in_timezones.return_value = [
        {"zoneNumber": 1, "secsInZone": 300.0},
        {"zoneNumber": 2, "secsInZone": 600.0},
        {"zoneNumber": 3, "secsInZone": 1200.0},
        {"zoneNumber": 4, "secsInZone": 500.0},
        {"zoneNumber": 5, "secsInZone": 100.0},
    ]
    client.get_scheduled_workouts.return_value = [
        {
            "date": "2025-01-01",
            "workoutType": "base",
            "workoutDescription": "Easy run",
            "durationInSeconds": 3600,
            "intensityType": "easy",
        }
    ]
    return client


# ── aerobic decoupling ───────────────────────────────────────────────────────

def test_parse_splits():
    data = {"lapDTOs": [{"distance": 1000.0, "duration": 300, "averageHR": 140}]}
    assert _parse_splits(data) == [{"distance_m": 1000.0, "duration_s": 300, "avg_hr": 140}]


def test_parse_splits_empty():
    assert _parse_splits({}) == []


def test_compute_decoupling_hr_drift_is_positive():
    # steady pace, HR climbs from 135 to 150 across 6 even laps -> HR:pace ratio rises
    splits = [
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 135},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 138},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 140},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 145},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 148},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 150},
    ]
    result = _compute_decoupling(splits)
    assert result is not None
    assert result > 0


def test_compute_decoupling_steady_effort_near_zero():
    splits = [{"distance_m": 1000.0, "duration_s": 300, "avg_hr": 140} for _ in range(6)]
    assert _compute_decoupling(splits) == 0.0


def test_compute_decoupling_too_few_splits():
    splits = [{"distance_m": 1000.0, "duration_s": 300, "avg_hr": 140} for _ in range(3)]
    assert _compute_decoupling(splits) is None


def test_compute_decoupling_ignores_malformed_laps():
    # one lap missing distance_m is filtered internally; 5 remaining valid
    # laps is still >= the 4-lap minimum, so this should still compute.
    splits = [
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 135},
        {"distance_m": None, "duration_s": 300, "avg_hr": 138},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 140},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 145},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 148},
        {"distance_m": 1000.0, "duration_s": 300, "avg_hr": 150},
    ]
    assert _compute_decoupling(splits) is not None


# ── HR time-in-zone ──────────────────────────────────────────────────────────

def test_parse_hr_zones():
    data = [{"zoneNumber": 1, "secsInZone": 300.0, "zoneLowBoundary": 95},
            {"zoneNumber": 2, "secsInZone": 120.0}]
    assert _parse_hr_zones(data) == [{"zone": 1, "seconds": 300.0, "low_bpm": 95.0},
                                     {"zone": 2, "seconds": 120.0, "low_bpm": None}]


def test_parse_hr_zones_empty():
    assert _parse_hr_zones({}) == []
    assert _parse_hr_zones([]) == []


def test_parse_hr_zones_ignores_zero_or_missing_zone():
    data = [{"zoneNumber": 0, "secsInZone": 50.0}, {"secsInZone": 50.0}, {"zoneNumber": 1, "secsInZone": 300.0}]
    assert _parse_hr_zones(data) == [{"zone": 1, "seconds": 300.0, "low_bpm": None}]


def test_fetch_and_store_hr_zones_skips_non_running(tmp_db):
    client = MagicMock()
    _fetch_and_store_hr_zones(tmp_db, client, "1", "cycling", 3600)
    client.get_activity_hr_in_timezones.assert_not_called()


def test_fetch_and_store_hr_zones_skips_short_activity(tmp_db):
    client = MagicMock()
    _fetch_and_store_hr_zones(tmp_db, client, "1", "running", 60)
    client.get_activity_hr_in_timezones.assert_not_called()


def test_fetch_and_store_hr_zones_stores_zones_and_raw_payload(tmp_db):
    client = MagicMock()
    client.get_activity_hr_in_timezones.return_value = [
        {"zoneNumber": 1, "secsInZone": 300.0},
        {"zoneNumber": 3, "secsInZone": 900.0},
    ]
    _fetch_and_store_hr_zones(tmp_db, client, "42", "running", 1800)
    tmp_db.commit()

    rows = tmp_db.execute(
        "SELECT zone, seconds FROM activity_hr_zones WHERE activity_id='42' ORDER BY zone"
    ).fetchall()
    assert [tuple(r) for r in rows] == [(1, 300.0), (3, 900.0)]

    payload = tmp_db.execute(
        "SELECT COUNT(*) FROM raw_import_payloads WHERE endpoint='get_activity_hr_in_timezones'"
    ).fetchone()[0]
    assert payload == 1


def test_fetch_and_store_hr_zones_skips_if_already_fetched(tmp_db):
    tmp_db.execute("INSERT INTO activity_hr_zones(activity_id, zone, seconds, low_bpm) VALUES ('42', 1, 100.0, 95)")
    tmp_db.commit()

    client = MagicMock()
    _fetch_and_store_hr_zones(tmp_db, client, "42", "running", 1800)
    client.get_activity_hr_in_timezones.assert_not_called()


def test_fetch_and_store_hr_zones_refetches_rows_stored_without_boundaries(tmp_db):
    # Stored before low_bpm existed: fetch once more so the LTHR three-zone split has bounds.
    tmp_db.execute("INSERT INTO activity_hr_zones(activity_id, zone, seconds) VALUES ('42', 1, 100.0)")
    tmp_db.commit()
    client = MagicMock()
    client.get_activity_hr_in_timezones.return_value = [
        {"zoneNumber": 1, "secsInZone": 100.0, "zoneLowBoundary": 95}]
    _fetch_and_store_hr_zones(tmp_db, client, "42", "running", 1800)
    assert tmp_db.execute(
        "SELECT low_bpm FROM activity_hr_zones WHERE activity_id='42'").fetchone()[0] == 95.0


def test_run_import_no_credentials(tmp_db, monkeypatch):
    monkeypatch.delenv("GARMIN_EMAIL", raising=False)
    monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    result = run_import(tmp_db, days=1)
    assert result["skipped"] is True


def test_run_import_with_mock_client(tmp_db, monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", "fake-token-store-value-that-is-long-enough-to-be-treated-as-token-data-not-a-path-xxxxxxxxx")

    mock_client = _make_mock_client()

    with patch("app.importers.garmin._client", return_value=mock_client):
        result = run_import(tmp_db, days=1)

    assert not result.get("skipped")
    assert result["rows_upserted"] > 0

    # raw payload was stored
    payload_count = tmp_db.execute(
        "SELECT COUNT(*) FROM raw_import_payloads"
    ).fetchone()[0]
    assert payload_count > 0

    # core metrics present
    hrv = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE metric='hrv' AND source='garmin'"
    ).fetchone()
    assert hrv is not None and hrv[0] == 52.0

    rhr = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE metric='resting_hr' AND source='garmin'"
    ).fetchone()
    assert rhr is not None and rhr[0] == 55.0

    # activity stored
    activity = tmp_db.execute(
        "SELECT type FROM garmin_activities WHERE activity_id='999'"
    ).fetchone()
    assert activity is not None and activity[0] == "running"

    # per-activity HR time-in-zone stored alongside decoupling
    zone_rows = tmp_db.execute(
        "SELECT zone, seconds FROM activity_hr_zones WHERE activity_id='999' ORDER BY zone"
    ).fetchall()
    assert [tuple(r) for r in zone_rows] == [(1, 300.0), (2, 600.0), (3, 1200.0), (4, 500.0), (5, 100.0)]


# ── write-back (push_weight / push_blood_pressure) ──────────────────────────

def test_push_weight_not_configured(monkeypatch):
    monkeypatch.delenv("GARMIN_EMAIL", raising=False)
    monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    assert push_weight(80.0) is False


def test_push_weight_success(monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", "fake-token-store-value-that-is-long-enough-xxxxxxxxx")
    mock_client = MagicMock()
    with patch("app.importers.garmin._client", return_value=mock_client):
        assert push_weight(80.0, ts="2025-06-01T09:00:00+00:00") is True
    mock_client.add_weigh_in.assert_called_once()
    _, kwargs = mock_client.add_weigh_in.call_args
    assert kwargs["weight"] == 80.0
    assert kwargs["unitKey"] == "kg"


def test_push_weight_failure_is_swallowed(monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", "fake-token-store-value-that-is-long-enough-xxxxxxxxx")
    mock_client = MagicMock()
    mock_client.add_weigh_in.side_effect = RuntimeError("boom")
    with patch("app.importers.garmin._client", return_value=mock_client):
        assert push_weight(80.0) is False


def test_push_blood_pressure_not_configured(monkeypatch):
    monkeypatch.delenv("GARMIN_EMAIL", raising=False)
    monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
    monkeypatch.delenv("GARMINTOKENS", raising=False)
    assert push_blood_pressure(120, 80, 65) is False


def test_push_blood_pressure_success(monkeypatch):
    monkeypatch.setenv("GARMINTOKENS", "fake-token-store-value-that-is-long-enough-xxxxxxxxx")
    mock_client = MagicMock()
    with patch("app.importers.garmin._client", return_value=mock_client):
        assert push_blood_pressure(120, 80, 65, ts="2025-06-01T08:00:00+00:00") is True
    mock_client.set_blood_pressure.assert_called_once()
    _, kwargs = mock_client.set_blood_pressure.call_args
    assert kwargs["systolic"] == 120
    assert kwargs["diastolic"] == 80
    assert kwargs["pulse"] == 65


def test_parse_sleep_episode_bounds(tmp_db):
    data = {"dailySleepDTO": {"sleepTimeSeconds": 30000,
                              "sleepStartTimestampGMT": 1792268679000,
                              "sleepEndTimestampGMT": 1792298799000}}
    _parse_sleep(tmp_db, "2025-01-01", data)
    got = dict(tmp_db.execute(
        "SELECT metric, value FROM raw_daily_metrics WHERE metric LIKE 'sleep_%_epoch'").fetchall())
    assert got == {"sleep_start_epoch": 1792268679.0, "sleep_end_epoch": 1792298799.0}


def test_compute_decoupling_skips_interval_sessions():
    # 1km reps at 3:30 with 1km jogs at 6:00: pace structure, not aerobic drift
    splits = [{"distance_m": 1000.0, "duration_s": 210 if i % 2 == 0 else 360, "avg_hr": 160 if i % 2 == 0 else 130}
              for i in range(8)]
    assert _compute_decoupling(splits) is None


def test_compute_decoupling_ignores_short_final_lap_for_steadiness():
    splits = [{"distance_m": 1000.0, "duration_s": 300, "avg_hr": 140} for _ in range(6)]
    splits.append({"distance_m": 150.0, "duration_s": 30, "avg_hr": 150})  # sprint finish remainder
    assert _compute_decoupling(splits) is not None


def test_parse_lactate_threshold_speed_in_tens_of_mps(tmp_db):
    # Real Garmin payload shape: 0.3806 means 3.806 m/s (4:23/km), not 0.38 m/s (43.8 min/km)
    _parse_lactate_threshold(tmp_db, "2025-01-01", {"speed_and_heart_rate": {"speed": 0.3806, "heartRate": 162}})
    pace = tmp_db.execute(
        "SELECT value FROM raw_daily_metrics WHERE metric='lactate_threshold_pace_min_per_km'").fetchone()[0]
    assert pace == pytest.approx(4.38, abs=0.01)


def test_parse_hr_zones_keeps_zero_second_zones():
    data = [{"zoneNumber": 4, "secsInZone": 0.0, "zoneLowBoundary": 143},
            {"zoneNumber": 5, "secsInZone": 0.0, "zoneLowBoundary": 161}]
    assert _parse_hr_zones(data) == [{"zone": 4, "seconds": 0.0, "low_bpm": 143.0},
                                     {"zone": 5, "seconds": 0.0, "low_bpm": 161.0}]


# ── token persistence / auth failure visibility ─────────────────────────────────────

import hashlib as _hashlib
from pathlib import Path as _Path


def _secret(tag: str) -> str:
    return json.dumps({"di_token": f"access-{tag}", "di_refresh_token": f"refresh-{tag}",
                       "di_client_id": "client"})


@pytest.fixture
def token_env(monkeypatch, tmp_path):
    store = tmp_path / "garmin_tokens"
    monkeypatch.setenv("GARMIN_TOKENSTORE", str(store))
    monkeypatch.delenv("GARMIN_EMAIL", raising=False)
    monkeypatch.delenv("GARMIN_PASSWORD", raising=False)
    return store


def _fake_login(monkeypatch, seen):
    """Replace only the network round-trip; the token store handling is the real library's."""
    from garminconnect import Garmin

    def login(self, tokenstore=None):
        self.client.load(tokenstore)          # what the real login() does first
        seen.append((tokenstore, self.client.di_refresh_token))
        return None, None
    monkeypatch.setattr(Garmin, "login", login)


def test_login_seeds_token_store_from_secret_and_logs_in_from_it(monkeypatch, token_env):
    from app.importers.garmin import _login
    seen = []
    _fake_login(monkeypatch, seen)
    monkeypatch.setenv("GARMINTOKENS", _secret("v1"))
    _login()
    assert seen == [(str(token_env), "refresh-v1")]
    assert list(token_env.glob("*.json"))


def test_login_keeps_refreshed_tokens_while_secret_is_unchanged(monkeypatch, token_env):
    """The restart case: the library refreshed + persisted newer tokens; the old secret must
    not clobber them on the next boot (that was the bug: stale refresh token -> auth failure)."""
    from app.importers.garmin import _login
    seen = []
    _fake_login(monkeypatch, seen)
    monkeypatch.setenv("GARMINTOKENS", _secret("v1"))
    _login()
    tokfile = next(token_env.glob("*.json"))
    tokfile.write_text(_secret("rotated"))              # as written by a token refresh
    _login()
    assert seen[-1][1] == "refresh-rotated"


def test_login_reseeds_when_secret_is_replaced(monkeypatch, token_env):
    """`fly secrets set GARMINTOKENS=...` after an outage must win over a dead store."""
    from app.importers.garmin import _login
    seen = []
    _fake_login(monkeypatch, seen)
    monkeypatch.setenv("GARMINTOKENS", _secret("v1"))
    _login()
    next(token_env.glob("*.json")).write_text(_secret("dead"))
    monkeypatch.setenv("GARMINTOKENS", _secret("v2"))
    _login()
    assert seen[-1][1] == "refresh-v2"


def test_login_failure_raises_actionable_error(monkeypatch, token_env):
    from garminconnect import Garmin, GarminConnectAuthenticationError
    from app.importers.garmin import GarminAuthError, _login

    def boom(self, tokenstore=None):
        raise GarminConnectAuthenticationError("Username and password are required")
    monkeypatch.setattr(Garmin, "login", boom)
    monkeypatch.setenv("GARMINTOKENS", _secret("v1"))
    with pytest.raises(GarminAuthError) as exc:
        _login()
    assert "garmin_get_tokens.py" in str(exc.value) and "GARMINTOKENS" in str(exc.value)


def test_login_rate_limit_is_not_reported_as_expired_tokens(monkeypatch, token_env):
    from garminconnect import Garmin, GarminConnectTooManyRequestsError
    from app.importers.garmin import GarminAuthError, _login

    def boom(self, tokenstore=None):
        raise GarminConnectTooManyRequestsError("429")
    monkeypatch.setattr(Garmin, "login", boom)
    monkeypatch.setenv("GARMINTOKENS", _secret("v1"))
    with pytest.raises(GarminAuthError) as exc:
        _login()
    assert "rate-limited" in str(exc.value) and "garmin_get_tokens" not in str(exc.value)


def test_path_style_garmintokens_is_left_to_the_library(monkeypatch, tmp_path):
    from app.importers.garmin import _login
    from garminconnect import Garmin
    seen = []
    monkeypatch.setattr(Garmin, "login", lambda self, tokenstore=None: seen.append(tokenstore))
    monkeypatch.setenv("GARMINTOKENS", str(tmp_path / "tokens.json"))
    _login()
    assert seen == [None]                                   # library reads the env path itself


_ENDPOINTS = ("get_stats", "get_hrv_data", "get_sleep_data", "get_stress_data", "get_heart_rates",
              "get_training_readiness", "get_training_status", "get_spo2_data", "get_respiration_data",
              "get_intensity_minutes_data", "get_daily_weigh_ins", "get_body_battery",
              "get_activities_by_date", "get_scheduled_workouts", "get_blood_pressure", "get_cycling_ftp",
              "get_hydration_data", "get_lactate_threshold")


def _stub_client(default, **overrides):
    """Garmin client whose every endpoint returns `default` (or raises it, if an exception)."""
    client = MagicMock()
    for name in _ENDPOINTS:
        value = overrides.get(name, default)
        mock = getattr(client, name)
        if isinstance(value, Exception):
            mock.side_effect = value
        else:
            mock.return_value = value
    return client


def test_run_import_fails_loudly_when_every_call_fails(monkeypatch, tmp_db):
    """Login fine, every endpoint rejected: used to be recorded status=ok, 0 rows."""
    from app.importers.garmin import GarminImportError, run_import
    monkeypatch.setenv("GARMINTOKENS", "fake")
    client = _stub_client(default=Exception("401 Unauthorized"))
    with patch("app.importers.garmin._client", return_value=client):
        with pytest.raises(GarminImportError) as exc:
            run_import(tmp_db, days=1)
    assert "nothing imported" in str(exc.value) and "garmin_get_tokens.py" in str(exc.value)


def test_run_import_partial_failures_still_succeed_and_are_counted(monkeypatch, tmp_db):
    from app.importers.garmin import run_import
    monkeypatch.setenv("GARMINTOKENS", "fake")
    client = _stub_client(default=None, get_stats={"totalSteps": 1234, "restingHeartRate": 55},
                          get_hrv_data=Exception("boom"))
    with patch("app.importers.garmin._client", return_value=client):
        result = run_import(tmp_db, days=1)
    assert result["rows_upserted"] > 0 and result["endpoint_failures"] >= 1


def test_login_falls_back_to_inline_secret_when_store_cannot_be_seeded(monkeypatch, token_env):
    """A valid secret must not stop working because the volume path is unusable."""
    import app.importers.garmin as g
    from garminconnect import Garmin
    seen = []
    monkeypatch.setattr(Garmin, "login", lambda self, tokenstore=None: seen.append(tokenstore))
    monkeypatch.setattr(g, "_seed_token_store", lambda secret, store: (_ for _ in ()).throw(OSError("read-only")))
    secret = _secret("v1")
    monkeypatch.setenv("GARMINTOKENS", secret)
    g._login()
    assert seen == [secret]                       # inline JSON handed to the library directly


def test_json_store_path_keeps_refreshed_tokens(monkeypatch, tmp_path):
    """GARMIN_TOKENSTORE pointing at a .json file: the marker used to be written *inside* it,
    failed, and every login re-seeded over refreshed tokens."""
    from app.importers.garmin import _login
    store = tmp_path / "tokens.json"
    monkeypatch.setenv("GARMIN_TOKENSTORE", str(store))
    seen = []
    _fake_login(monkeypatch, seen)
    monkeypatch.setenv("GARMINTOKENS", _secret("v1"))
    _login()
    store.write_text(_secret("rotated"))
    _login()
    assert seen[-1][1] == "refresh-rotated"


def test_legacy_garth_files_do_not_count_as_a_seeded_store(monkeypatch, token_env):
    from app.importers.garmin import _login
    token_env.mkdir(parents=True)
    (token_env / "oauth1_token.json").write_text("{}")
    secret = _secret("v1")
    (token_env / "garmin_tokens.json.seeded_from").write_text(_hashlib.sha256(secret.encode()).hexdigest())
    seen = []
    _fake_login(monkeypatch, seen)
    monkeypatch.setenv("GARMINTOKENS", secret)
    _login()                                      # marker matches but there is no real token file
    assert seen[-1][1] == "refresh-v1"


def test_run_import_not_found_on_optional_endpoint_over_empty_window_is_ok(monkeypatch, tmp_db):
    """Empty window + one 404 on an optional endpoint: not a failed run."""
    from app.importers.garmin import run_import
    monkeypatch.setenv("GARMINTOKENS", "fake")
    client = _stub_client(default=None, get_cycling_ftp=Exception("GarminConnectNotFoundError: 404"))
    with patch("app.importers.garmin._client", return_value=client):
        result = run_import(tmp_db, days=1)
    assert result["rows_upserted"] == 0 and result["endpoint_failures"] >= 1


def test_run_import_auth_failure_is_an_error_even_if_other_calls_succeeded(monkeypatch, tmp_db):
    from app.importers.garmin import GarminImportError, run_import
    monkeypatch.setenv("GARMINTOKENS", "fake")
    client = _stub_client(default=None, get_stats=Exception("GarminConnectAuthenticationError: 401"))
    with patch("app.importers.garmin._client", return_value=client):
        with pytest.raises(GarminImportError) as exc:
            run_import(tmp_db, days=1)
    assert "garmin_get_tokens.py" in str(exc.value)
