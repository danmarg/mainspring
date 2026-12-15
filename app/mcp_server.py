"""
MCP server — data layer only.

Tools:
  log_meal       log_caffeine    log_alcohol    log_hydration   log_soreness
  amend_log      delete_log
  get_logs       get_daily_metrics
  get_suggested_workout   get_workout_context
  get_source_config   set_source_preference

Mounted at /mcp by main.py. Auth is handled by OAuth 2.1 via FastMCP's
built-in auth machinery (MainspringOAuthProvider in mcp_oauth.py).
The login page lives at /mcp-auth/login on the main FastAPI app.
"""

import asyncio
import functools
import hashlib
from concurrent.futures import ThreadPoolExecutor
import logging
import json
import math
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from datetime import date as date_cls  # unshadowed alias: some tools take a `date` parameter
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server import FastMCP
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions

from app import auth
from app.db import db, get_connection, utc_now

log = logging.getLogger(__name__)

_base_url = os.getenv("APP_BASE_URL", "https://your-app.fly.dev")

from app.mcp_oauth import MainspringOAuthProvider

mcp = FastMCP(
    "mainspring",
    host="0.0.0.0",
    streamable_http_path="/",
    # Stateful sessions. Previously ran stateless because Fly's auto_stop_machines
    # "stop" fully tears down the process between calls, killing any in-memory
    # session and 404ing the client's next Mcp-Session-Id. But stateless mode has
    # its own cost: every single call redoes the full initialize -> notifications/
    # initialized -> tools/call handshake as three independent, unordered HTTP
    # requests with no shared state between them, which can race and 400 even on
    # an already-warm machine. Paired with fly.toml's auto_stop_machines =
    # "suspend" (freezes/thaws the whole process, including in-memory session
    # state, instead of destroying it), stateful sessions now survive an autostop
    # cycle without needing that handshake on every call — but this reduces the
    # exposure rather than eliminating it, since the *first* call of any session
    # still pays the same handshake and can still race. Duplicate manual_logs
    # writes recurred after this change (2026-08-17); see tool_call_log below,
    # added to get real evidence next time instead of guessing.
    stateless_http=False,
    auth_server_provider=MainspringOAuthProvider(base_url=_base_url),
    auth=AuthSettings(
        issuer_url=f"{_base_url}/mcp",
        resource_server_url=f"{_base_url}/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True),
    ),
)


# ── tool-call diagnostic log ──────────────────────────────────────────────────
#
# Wraps every tool invocation to record it in tool_call_log (see schema.sql).
# Fly's log buffer is short-lived and had already rotated past the relevant
# window the last two times a client-perceived "server error" turned into a
# duplicate manual_logs write — this survives on the persistent volume instead,
# so the next occurrence is diagnosable: was there really an exception, was the
# call slow enough to explain a client-side timeout, and how far apart (if at
# all) were the retried calls.

_TOOL_CALL_LOG_RETENTION_DAYS = 30

# Dedicated pools. The default asyncio executor is tiny (min(32, cpus+4) = 5 on
# this 1-vCPU machine): a handful of write tools all waiting behind an import's
# write lock would exhaust it and queue every later call — reads included.
# Logging gets its own pool so diagnostics can never starve real tool calls.
_TOOL_POOL = ThreadPoolExecutor(max_workers=32, thread_name_prefix="mcp-tool")
_LOG_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mcp-log")


def _write_tool_call_log(start, name, arguments, duration_ms, outcome, error, result) -> None:
    conn = get_connection()
    try:
        # Short timeout (db() defaults to 5min): drop the row rather than wait on
        # a long-held import write lock — this is diagnostics only.
        conn.execute("PRAGMA busy_timeout=1000")
        conn.execute(
            "INSERT INTO tool_call_log(ts, tool, arguments_json, duration_ms, outcome, error, result_repr) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                start.isoformat(), name, json.dumps(arguments, default=str)[:2000],
                round(duration_ms, 1), outcome, error,
                repr(result)[:500] if result is not None else None,
            ),
        )
        cutoff = (start - timedelta(days=_TOOL_CALL_LOG_RETENTION_DAYS)).isoformat()
        conn.execute("DELETE FROM tool_call_log WHERE ts < ?", (cutoff,))
        conn.commit()
    finally:
        conn.close()


def _write_tool_call_log_safe(*args) -> None:
    try:
        _write_tool_call_log(*args)
    except Exception:
        pass  # diagnostics only; dropped on lock contention or any other failure


def _install_tool_call_logging(server: FastMCP) -> None:
    original_call_tool = server._tool_manager.call_tool

    @functools.wraps(original_call_tool)
    async def logged_call_tool(name, arguments, *args, **kwargs):
        start = datetime.now(timezone.utc)
        outcome, error, result, result_val = "ok", None, None, None
        try:
            result_val = await original_call_tool(name, arguments, *args, **kwargs)
            result = result_val
            return result_val
        except Exception as e:
            outcome, error = "error", f"{type(e).__name__}: {e}"
            raise
        finally:
            duration_ms = (datetime.now(timezone.utc) - start).total_seconds() * 1000
            # Off the event loop, and best-effort: a write blocked behind an import
            # must neither freeze the server nor delay the tool's response.
            # Fire-and-forget: not awaited, so even the 1s lock wait never delays
            # the response (and a cancelled request doesn't abandon the row).
            try:
                asyncio.get_running_loop().run_in_executor(
                    _LOG_POOL, _write_tool_call_log_safe,
                    start, name, arguments, duration_ms, outcome, error, result,
                )
            except Exception:
                pass  # diagnostic logging must never break the actual tool call

    server._tool_manager.call_tool = logged_call_tool


_install_tool_call_logging(mcp)


# ── helpers ─────────────────────────────────────────────────────────────────

def _ts_or_now(ts: Optional[str]) -> str:
    if ts:
        return ts
    return datetime.now(timezone.utc).isoformat()


def _date_or_today(d: Optional[str]) -> str:
    return d or date.today().isoformat()


def _notable_sources(source_flags_json: Optional[str]) -> dict:
    """Parse source_flags_json and keep only non-default attributions.

    source_flags_json carries a source label for nearly every populated
    metric each day, mostly just 'garmin' (the default priority) — echoing
    all of that back doubles the row size for no LLM benefit. Only surface
    entries that deviate from the default, e.g. 'google_health', 'synthetic',
    'derived', 'manual', so `sources` reads as "here's what's unusual today."
    """
    if not source_flags_json:
        return {}
    flags = json.loads(source_flags_json)
    return {k: v for k, v in flags.items() if v != "garmin"}


# Units are carried by key/parameter names (protein_g, amount_mg), so a value is only
# meaningful under a name that states its unit. Anything else is rejected rather than
# stored, since a unitless or mislabelled amount silently corrupts daily totals and the
# correlations built on them.
MACRO_KEYS = ("protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g", "sodium_mg")
LOG_UNITS = {"caffeine": "mg", "alcohol": "units", "hydration": "ml", "weight": "kg",
             "blood_pressure": "mmHg", "rpe": "/10", "energy": "/5"}


def _macros_error(macros) -> str | None:
    if not isinstance(macros, dict):
        return "Error: estimated_macros must be an object like {\"protein_g\": 30, \"carbs_g\": 45, \"fat_g\": 12}"
    unknown = [k for k in macros if k not in MACRO_KEYS]
    if unknown:
        return (f"Error: estimated_macros keys must state their unit — got {', '.join(map(str, unknown))}; "
                f"use {', '.join(MACRO_KEYS)} (grams, sodium in mg)")
    bad = [k for k, v in macros.items() if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0]
    if bad:
        return (f"Error: estimated_macros values must be plain non-negative numbers in the key's unit "
                f"(e.g. 30, not \"30g\") — check {', '.join(bad)}")
    return None


def _fmt_num(x: float) -> str:
    """Render a number for a status string without a spurious .0 (e.g. 95 not 95.0)."""
    r = round(x, 2)
    return str(int(r)) if r == int(r) else str(r)


def _clean(obj):
    """Recursively round floats to 2dp and collapse whole numbers to int.

    Applied at tool-return boundaries so an LLM reads '72' / '0.31' instead of
    '71.999999997' / '0.3073529411764706' straight out of SQLite/numpy math."""
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        r = round(obj, 2)
        return int(r) if r == int(r) else r
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return obj


def _clean_output(fn):
    """Decorator: clean a tool's dict/list return value before FastMCP serializes it."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _clean(fn(*args, **kwargs))
    return wrapper


def _prune_empty(obj):
    """Recursively drop dict entries whose value is an empty list/dict.

    Only safe for single-object (non-tabular) returns: dropping an empty
    field from one row of a homogeneous list-of-records (e.g. get_daily_metrics)
    would make sibling rows' schemas inconsistent, which is worse for an LLM
    than a present-but-empty field. Use _clean_and_prune only on tools that
    return one dict, not a list of per-date/per-item records.
    """
    if isinstance(obj, dict):
        pruned = {k: _prune_empty(v) for k, v in obj.items()}
        return {k: v for k, v in pruned.items() if v != [] and v != {}}
    if isinstance(obj, list):
        return [_prune_empty(v) for v in obj]
    return obj


def _clean_and_prune(fn):
    """Decorator: _clean() then _prune_empty() a tool's single-object dict return."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return _prune_empty(_clean(fn(*args, **kwargs)))
    return wrapper


def _renormalize_date(*ts_iso: str) -> None:
    """Refresh daily_metrics for the health date(s) of the given timestamps so the
    change is immediately visible.

    Deliberately only rebuild_daily_metrics for those dates — not the full
    run_normalization. A manual log can't change day_timezone or activities, and
    the full job deletes + rebuilds every activity and prunes raw payloads, all in
    one write transaction: that made every log_hydration/weight/BP call slow and
    lock-prone (a multi-second hold behind any import) for no benefit.

    Both the day-timezone health date (instant-type logs) and the UTC date
    (date-literal logs like rpe) are refreshed; pass old and new ts when a log
    moves."""
    try:
        from app.db import local_health_date
        from app.normalize import rebuild_daily_metrics
        dates: set[str] = set()
        with db() as conn:
            for ts in ts_iso:
                if not ts:
                    continue
                dates.add(local_health_date(conn, ts))
                dates.add(conn.execute("SELECT DATE(?)", (ts,)).fetchone()[0] or ts[:10])
            dates.discard(None)
            if dates:
                rebuild_daily_metrics(conn, dates=dates)
    except Exception:
        # best-effort; the next import run's normalization will catch it
        log.exception("renormalize after manual log failed for %s", ts_iso)


# ── log tools ───────────────────────────────────────────────────────────────

@mcp.tool()
def log_meal(
    description: str,
    ts: Optional[str] = None,
    estimated_calories: Optional[int] = None,
    estimated_macros: Optional[dict] = None,
    confidence: Optional[str] = None,
) -> str:
    """Log a meal. ts is UTC ISO-8601 (defaults to now). estimated_macros is
    {protein_g, carbs_g, fat_g} in grams (optionally fiber_g, sugar_g, sodium_mg); keys
    without a unit suffix or non-numeric values are rejected. confidence:
    'photo_estimate' | 'user_confirmed'."""
    if estimated_macros is not None and (err := _macros_error(estimated_macros)):
        return err
    event_ts = _ts_or_now(ts)
    with db() as conn:
        conn.execute(
            """
            INSERT INTO manual_logs
              (ts, type, description, estimated_calories, estimated_macros_json, confidence, created_at)
            VALUES (?,?,?,?,?,?,?)
            """,
            (
                event_ts,
                "meal",
                description,
                estimated_calories,
                json.dumps(estimated_macros) if estimated_macros else None,
                confidence,
                utc_now(),
            ),
        )
    _renormalize_date(event_ts)
    return f"Logged meal at {event_ts}: {description}"


@mcp.tool()
def log_caffeine(
    description: str,
    ts: Optional[str] = None,
    amount_mg: Optional[float] = None,
) -> str:
    """Log a caffeine intake. amount_mg (milligrams) is required — estimate it if the user
    didn't say (espresso ~65 mg, filter coffee ~95 mg/cup, black tea ~45 mg)."""
    if amount_mg is None or isinstance(amount_mg, bool) or not isinstance(amount_mg, (int, float)) or amount_mg <= 0:
        return ("Error: amount_mg is required — a positive number of milligrams "
                "(estimate if unknown: espresso ~65 mg, filter coffee ~95 mg/cup)")
    event_ts = _ts_or_now(ts)
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) VALUES (?,?,?,?,?,?)",
            (event_ts, "caffeine", description, amount_mg, "mg", utc_now()),
        )
    _renormalize_date(event_ts)
    return f"Logged caffeine at {event_ts}: {description}" + (f" ({_fmt_num(amount_mg)}mg)" if amount_mg else "")


@mcp.tool()
def log_energy(level: int, ts: Optional[str] = None, note: Optional[str] = None) -> str:
    """Log perceived energy 1-5 at a moment in time (defaults to now)."""
    if not 1 <= level <= 5:
        return "Error: level must be between 1 and 5"
    event_ts = _ts_or_now(ts)
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) VALUES (?,?,?,?,?,?)",
            (event_ts, "energy", note, float(level), "/5", utc_now()),
        )
    return f"Logged energy {level}/5 at {event_ts}" + (f": {note}" if note else "")


@mcp.tool()
def get_energy_calibration() -> dict:
    """Return the latest exercise-strain decay suggestion, plus `readiness_validation`:
    how well the readiness score and each of its components track morning energy logs
    (Spearman rho over the last 180 days). Neither is ever auto-applied."""
    from app.calibration import latest_energy_calibration, readiness_validation
    with db() as conn:
        validation = readiness_validation(conn)
    return {**(latest_energy_calibration() or {"status": "not_run"}), "readiness_validation": validation}


@mcp.tool()
def log_alcohol(
    description: str,
    ts: Optional[str] = None,
    units: Optional[float] = None,
) -> str:
    """Log alcohol consumption. units is standard UK units (1 unit = 8g ethanol)."""
    event_ts = _ts_or_now(ts)
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) VALUES (?,?,?,?,?,?)",
            (event_ts, "alcohol", description, units, "units", utc_now()),
        )
    _renormalize_date(event_ts)
    return f"Logged alcohol at {event_ts}: {description}" + (f" ({_fmt_num(units)} units)" if units else "")


# ── amend / delete tools ────────────────────────────────────────────────────

@mcp.tool()
def amend_log(
    log_id: int,
    ts: Optional[str] = None,
    description: Optional[str] = None,
    quantity: Optional[float] = None,
    unit: Optional[str] = None,
    estimated_calories: Optional[int] = None,
    estimated_macros: Optional[dict] = None,
    confidence: Optional[str] = None,
) -> str:
    """Amend an existing manual log entry (meal/caffeine/alcohol/note) by id.
    Only the fields provided are updated; omitted fields are left unchanged.
    unit must be the log type's own unit (caffeine mg, alcohol units, hydration ml,
    weight kg); estimated_macros follows log_meal's unit-suffixed keys.
    Use get_logs to find the id."""
    if estimated_macros is not None and (err := _macros_error(estimated_macros)):
        return err
    fields = {
        "ts": ts,
        "description": description,
        "quantity": quantity,
        "unit": unit,
        "estimated_calories": estimated_calories,
        "confidence": confidence,
    }
    if estimated_macros is not None:
        fields["estimated_macros_json"] = json.dumps(estimated_macros)
    fields = {k: v for k, v in fields.items() if v is not None}

    if not fields:
        return "No fields provided to amend."

    with db() as conn:
        existing = conn.execute("SELECT ts, type FROM manual_logs WHERE id=?", (log_id,)).fetchone()
        if not existing:
            return f"Error: no log with id {log_id}"
        old_ts, log_type = existing[0], existing[1]
        expected_unit = LOG_UNITS.get(log_type)
        if unit is not None and unit != expected_unit:
            return (f"Error: {log_type} logs are recorded in {expected_unit!r}; convert the quantity "
                    f"instead of changing the unit to {unit!r}" if expected_unit
                    else f"Error: {log_type} logs don't take a unit")
        set_clause = ", ".join(f"{k}=?" for k in fields)
        conn.execute(
            f"UPDATE manual_logs SET {set_clause} WHERE id=?",
            (*fields.values(), log_id),
        )
    _renormalize_date(old_ts, fields.get("ts") or old_ts)
    display = {("estimated_macros" if k == "estimated_macros_json" else k):
               (estimated_macros if k == "estimated_macros_json" else v)
               for k, v in fields.items()}
    return f"Amended log {log_id}: " + ", ".join(
        f"{k}={_fmt_num(v) if isinstance(v, float) else v}" for k, v in display.items()
    )


@mcp.tool()
def delete_log(log_id: int) -> str:
    """Delete a manual log entry (meal/caffeine/alcohol/note) by id.
    Use get_logs to find the id."""
    with db() as conn:
        existing = conn.execute("SELECT ts FROM manual_logs WHERE id=?", (log_id,)).fetchone()
        if not existing:
            return f"Error: no log with id {log_id}"
        conn.execute("DELETE FROM manual_logs WHERE id=?", (log_id,))
    _renormalize_date(existing[0])
    return f"Deleted log {log_id}"


# ── query tools ─────────────────────────────────────────────────────────────

def _local_date_utc_bounds(date_str: str, tz_name: str | None) -> tuple[str, str]:
    """Return (utc_start, utc_end_exclusive) for a local calendar date."""
    try:
        tz = ZoneInfo(tz_name or os.getenv("HOME_TZ", "UTC"))
    except (ZoneInfoNotFoundError, TypeError):
        tz = ZoneInfo("UTC")
    d = date.fromisoformat(date_str)
    local_start = datetime(d.year, d.month, d.day, tzinfo=tz)
    local_end = local_start + timedelta(days=1)
    return local_start.astimezone(timezone.utc).isoformat(), local_end.astimezone(timezone.utc).isoformat()


@mcp.tool()
@_clean_output
def get_logs(
    start_date: str,
    end_date: str,
    type: Optional[str] = None,
    tz: Optional[str] = None,
) -> list[dict]:
    """Return manual logs between start_date and end_date (YYYY-MM-DD, inclusive).
    type filters to 'meal' | 'caffeine' | 'alcohol' | 'energy' | 'note'.
    tz: IANA timezone name for the user's local date (e.g. 'America/New_York').
    Always pass tz when you know the user's timezone — logs are stored in UTC and
    date boundaries differ by up to a day without it."""
    utc_start, _ = _local_date_utc_bounds(start_date, tz)
    _, utc_end = _local_date_utc_bounds(end_date, tz)
    with db() as conn:
        if type:
            rows = conn.execute(
                "SELECT id, ts, type, description, quantity, unit, "
                "estimated_calories, estimated_macros_json, confidence, created_at "
                "FROM manual_logs "
                "WHERE ts >= ? AND ts < ? AND type=? ORDER BY ts",
                (utc_start, utc_end, type),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, ts, type, description, quantity, unit, "
                "estimated_calories, estimated_macros_json, confidence, created_at "
                "FROM manual_logs "
                "WHERE ts >= ? AND ts < ? ORDER BY ts",
                (utc_start, utc_end),
            ).fetchall()

    return [
        {
            "id": r[0],
            "ts": r[1],
            "type": r[2],
            "description": r[3],
            "quantity": r[4],
            "unit": r[5],
            "estimated_calories": r[6],
            "estimated_macros": json.loads(r[7]) if r[7] else None,
            "confidence": r[8],
            "created_at": r[9],
        }
        for r in rows
    ]


@mcp.tool()
@_clean_output
def get_daily_metrics(
    start_date: str,
    end_date: str,
) -> list[dict]:
    """Return normalized daily health metrics between start_date and end_date (YYYY-MM-DD).
    Includes HRV, sleep (incl. sleep-specific respiration and skin temperature deviation),
    stress, body battery, training readiness, training load, hydration, lactate threshold,
    FTP, recovery time, weight, blood pressure, caffeine, and alcohol."""
    with db() as conn:
        rows = conn.execute(
            """
            SELECT date, resting_hr, hrv,
                   sleep_score, sleep_duration_min,
                   sleep_deep_min, sleep_rem_min, sleep_light_min,
                   body_battery_high, body_battery_low,
                   stress_avg, training_readiness,
                   active_zone_minutes, spo2_avg, breathing_rate,
                   vo2max, steps,
                   acute_training_load, chronic_training_load, training_load_ratio,
                   caffeine_mg, alcohol_units, calories_estimated,
                   weight_kg, bp_systolic, bp_diastolic, bp_pulse,
                   rpe,
                   skin_temp_deviation, hydration_ml, max_hr,
                   lactate_threshold_hr, lactate_threshold_pace_min_per_km, ftp_watts,
                   sleep_breathing_rate, recovery_hours,
                   sleep_need_min, sleep_need_next_min, sleep_need_baseline_min,
                   source_flags_json
            FROM daily_metrics
            WHERE date BETWEEN ? AND ?
            ORDER BY date
            """,
            (start_date, end_date),
        ).fetchall()

    return [
        {
            "date": r[0],
            "resting_hr": r[1],
            "hrv": r[2],
            "sleep_score": r[3],
            "sleep_duration_min": r[4],
            "sleep_deep_min": r[5],
            "sleep_rem_min": r[6],
            "sleep_light_min": r[7],
            "body_battery_high": r[8],
            "body_battery_low": r[9],
            "stress_avg": r[10],
            "training_readiness": r[11],
            "active_zone_minutes": r[12],
            "spo2_avg": r[13],
            "breathing_rate": r[14],
            "vo2max": r[15],
            "steps": r[16],
            "acute_training_load": r[17],
            "chronic_training_load": r[18],
            "training_load_ratio": r[19],
            "caffeine_mg": r[20],
            "alcohol_units": r[21],
            "calories_estimated": r[22],
            "weight_kg": r[23],
            "bp_systolic": r[24],
            "bp_diastolic": r[25],
            "bp_pulse": r[26],
            "rpe": r[27],
            "skin_temp_deviation": r[28],
            "hydration_ml": r[29],
            "max_hr": r[30],
            "lactate_threshold_hr": r[31],
            "lactate_threshold_pace_min_per_km": r[32],
            "ftp_watts": r[33],
            "sleep_breathing_rate": r[34],
            "recovery_hours": r[35],
            "sleep_need_min": r[36],
            "sleep_need_next_min": r[37],
            "sleep_need_baseline_min": r[38],
            "sources": _notable_sources(r[39]),
        }
        for r in rows
    ]


@mcp.tool()
@_clean_and_prune
def get_suggested_workout(date: Optional[str] = None) -> dict | None:
    """Return Garmin's suggested workout for a given date (YYYY-MM-DD, defaults to today),
    plus the training-load context behind it: Garmin's own training_readiness (only on
    watches with that feature; omitted otherwise) alongside
    this service's own composite readiness score (HRV incl. day-to-day variability,
    debt-adjusted sleep, resting HR, and acute:chronic load — see app/readiness.py), plus a
    trailing-window illness/physiological-stress signal (RHR/HRV/skin-temp
    concordance — heuristic, not a diagnosis)."""
    from app.readiness import illness_risk_from_db, readiness_from_db

    d = _date_or_today(date)
    with db() as conn:
        sw = conn.execute(
            "SELECT workout_type, description, target_duration_min, target_intensity, raw_json "
            "FROM suggested_workouts WHERE date=? ORDER BY source LIMIT 1",
            (d,),
        ).fetchone()

        metrics = conn.execute(
            """SELECT training_readiness, hrv, stress_avg,
                      acute_training_load, chronic_training_load, training_load_ratio
               FROM daily_metrics WHERE date=?""",
            (d,),
        ).fetchone()

        readiness = readiness_from_db(conn, d)
        illness_risk = illness_risk_from_db(conn, d)

    if not sw:
        return None

    context = {"readiness": readiness, "illness_risk": illness_risk}
    if metrics:
        context.update({
            "training_readiness": metrics[0],
            "hrv": metrics[1],
            "stress_avg": metrics[2],
        })
        for key, val in zip(
            ("acute_training_load", "chronic_training_load", "training_load_ratio"),
            metrics[3:],
        ):
            if val is not None:
                context[key] = val

    return {
        "date": d,
        "workout_type": sw[0],
        "description": sw[1],
        "target_duration_min": sw[2],
        "target_intensity": sw[3],
        "training_context": context,
    }


# ── source preference tools ──────────────────────────────────────────────────

@mcp.tool()
def get_source_config() -> dict:
    """Return current per-metric source preferences and the default priority order."""
    from app.db import DEFAULT_SOURCE_PRIORITY
    with db() as conn:
        rows = conn.execute(
            "SELECT metric, canonical_source FROM source_config ORDER BY metric"
        ).fetchall()
    return {
        "default_priority": DEFAULT_SOURCE_PRIORITY,
        "overrides": {r[0]: r[1] for r in rows},
    }


@mcp.tool()
def set_source_preference(metric: str, source: str) -> str:
    """Set the canonical source for a metric. source must be 'garmin' or 'google_health'.
    Use 'activities' as the metric to set the preference for activity dedup.
    Note: 'resting_hr' and (when Google Health provides it) 'hrv' are recomputed
    from raw intraday samples in normalize.py regardless of this setting — see the
    README's "Which metrics come from which platform" section — so a preference
    set here has no effect on those two."""
    valid_sources = ("garmin", "google_health")
    if source not in valid_sources:
        return f"Error: source must be one of {valid_sources}"
    with db() as conn:
        conn.execute(
            "INSERT INTO source_config(metric, canonical_source) VALUES (?,?) "
            "ON CONFLICT(metric) DO UPDATE SET canonical_source=excluded.canonical_source",
            (metric, source),
        )
    return f"Set {metric} → {source}"


@mcp.tool()
def log_note(description: str, ts: Optional[str] = None) -> str:
    """Log a free-text note. ts is UTC ISO-8601 (defaults to now)."""
    event_ts = _ts_or_now(ts)
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, created_at) VALUES (?,?,?,?)",
            (event_ts, "note", description, utc_now()),
        )
    return f"Logged note at {event_ts}: {description}"


ROUTINES_DIR = Path(__file__).parent / "routines"


def _routine_names() -> list[str]:
    return sorted(p.stem for p in ROUTINES_DIR.glob("*.md"))


@mcp.tool()
def get_routine_instructions(name: str) -> dict:
    """Return the version-controlled instructions for an automated routine (e.g.
    "daily_workout"). Routines keep only a short bootstrap prompt (recipient, home
    timezone) and fetch their real instructions here, so instructions ship and are
    reviewed together with the tools and fields they reference. Follow the returned
    `instructions` exactly. Unknown names return an error listing the available ones."""
    if name not in _routine_names():
        return {"error": f"unknown routine {name!r}", "available": _routine_names()}
    path = ROUTINES_DIR / f"{name}.md"
    text = path.read_text(encoding="utf-8")
    return {
        "name": name,
        "version": hashlib.sha256(text.encode()).hexdigest()[:12],
        "instructions": text,
    }


# Comfortably longer than a routine run (data gathering + composing + sending takes a few
# minutes); there is deliberately no renewal/heartbeat, so a run that outlives the lease
# could be duplicated by a takeover.
CLAIM_LEASE_MINUTES = 120


@mcp.tool()
def claim_daily_recommendation(date: Optional[str] = None, kind: str = "daily_workout",
                               note: Optional[str] = None,
                               lease_minutes: int = CLAIM_LEASE_MINUTES) -> dict:
    """Atomically claim today's recommendation so it's produced once.

    Call this FIRST in a routine that may fire more than once a day (webhooks retry and
    syncs repeat). Returns {"claimed": true, "token": ...} to one caller per (date, kind);
    every concurrent or later caller gets {"claimed": false, "status": ...} and should
    stop without sending anything. A Gmail "already sent?" check can't do this:
    concurrent runs all pass it before any of them sends.

    The claim is a lease, not a permanent lock: if the claiming run dies before calling
    complete_daily_recommendation(), the claim expires after lease_minutes (default 120, no renewal) and a later
    run can take it over (claimed: true, reclaimed: true). Keep the returned token and
    pass it to release_/complete_daily_recommendation. This is at-least-once, not
    exactly-once: if the email send succeeded but the run then failed to complete the
    claim, a takeover can send a duplicate. date is YYYY-MM-DD (defaults to today)."""
    if not 0 <= lease_minutes <= 24 * 60:
        raise ValueError("lease_minutes must be between 0 and 1440")
    d = _date_or_today(date)
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    expires = (now_dt + timedelta(minutes=lease_minutes)).isoformat()
    token = uuid.uuid4().hex
    with db() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO recommendation_claims"
            "(date, kind, claimed_at, note, token, lease_expires_at) VALUES (?,?,?,?,?,?)",
            (d, kind, now, note, token, expires),
        )
        if cur.rowcount == 1:
            return {"date": d, "kind": kind, "claimed": True, "token": token,
                    "claimed_at": now, "lease_expires_at": expires}
        # Take over only an unfinished claim whose lease has run out; one UPDATE keeps
        # that atomic when several runs find the same expired claim.
        cur = conn.execute(
            "UPDATE recommendation_claims SET token=?, claimed_at=?, note=?, lease_expires_at=? "
            "WHERE date=? AND kind=? AND completed_at IS NULL "
            "AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
            (token, now, note, expires, d, kind, now),
        )
        if cur.rowcount == 1:
            return {"date": d, "kind": kind, "claimed": True, "reclaimed": True, "token": token,
                    "claimed_at": now, "lease_expires_at": expires}
        row = conn.execute(
            "SELECT claimed_at, completed_at, lease_expires_at FROM recommendation_claims "
            "WHERE date=? AND kind=?", (d, kind),
        ).fetchone()
    claimed_at, completed_at, lease_expires_at = row if row else (None, None, None)
    return {"date": d, "kind": kind, "claimed": False, "claimed_at": claimed_at,
            "status": "done" if completed_at else "in_progress",
            "lease_expires_at": lease_expires_at}


@mcp.tool()
def complete_daily_recommendation(token: str, date: Optional[str] = None,
                                  kind: str = "daily_workout") -> str:
    """Mark a claim as done once the recommendation has been sent, so it can't be taken
    over after its lease expires. token is the one claim_daily_recommendation returned;
    a stale token (the claim was taken over) changes nothing."""
    d = _date_or_today(date)
    with db() as conn:
        n = conn.execute(
            "UPDATE recommendation_claims SET completed_at=? "
            "WHERE date=? AND kind=? AND token=? AND completed_at IS NULL",
            (utc_now(), d, kind, token),
        ).rowcount
    return f"Completed {kind} for {d}" if n else f"No open {kind} claim for {d} with that token"


@mcp.tool()
def release_daily_recommendation(token: str, date: Optional[str] = None,
                                 kind: str = "daily_workout") -> str:
    """Undo a claim — only when the claiming run failed before sending anything, so a
    later run can retry at once instead of waiting for the lease to expire. token is the
    one claim_daily_recommendation returned; only the current owner can release, so a
    late release from an earlier run can't delete a later run's claim.

    Releasing a daily_workout claim also re-arms the morning webhook for that date, so the
    next import can fire the routine again (otherwise the once-per-day webhook row would
    leave a run that aborted, e.g. on unfinished sleep data, with no retry). Re-arming stops
    at MORNING_WEBHOOK_REARM_UNTIL_HOUR (default 12, home time) so a routine that keeps
    aborting can't re-fire all day."""
    d = _date_or_today(date)
    with db() as conn:
        n = conn.execute(
            "DELETE FROM recommendation_claims "
            "WHERE date=? AND kind=? AND token=? AND completed_at IS NULL",
            (d, kind, token),
        ).rowcount
        if n and kind == "daily_workout":
            try:
                tz = ZoneInfo(os.getenv("HOME_TZ", "UTC"))
            except ZoneInfoNotFoundError:
                tz = ZoneInfo("UTC")
            local = datetime.now(timezone.utc).astimezone(tz)
            if local.hour < int(os.getenv("MORNING_WEBHOOK_REARM_UNTIL_HOUR", "12")):
                conn.execute("DELETE FROM morning_webhooks WHERE date=?", (d,))
    return f"Released {kind} for {d}" if n else f"No open {kind} claim for {d} with that token"


@mcp.tool()
def log_weight(kg: float, ts: Optional[str] = None) -> str:
    """Log a weight measurement in kilograms. ts is UTC ISO-8601 (defaults to now).
    Queued for push to Garmin Connect on the next import run if Garmin
    credentials are configured (Google Health has no write API yet for this
    as of Q2 2026)."""
    event_ts = _ts_or_now(ts)
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) VALUES (?,?,?,?,?,?)",
            (event_ts, "weight", f"{_fmt_num(kg)}kg", kg, "kg", utc_now()),
        )
    _renormalize_date(event_ts)
    return f"Logged weight at {event_ts}: {_fmt_num(kg)}kg"


@mcp.tool()
def log_blood_pressure(
    systolic: int,
    diastolic: int,
    pulse: Optional[int] = None,
    ts: Optional[str] = None,
) -> str:
    """Log a blood pressure reading in mmHg. pulse is beats per minute (optional).
    ts is UTC ISO-8601 (defaults to now). Queued for push to Garmin Connect on
    the next import run if Garmin credentials are configured and pulse is
    provided — Garmin's write endpoint requires it (Google Health has no
    write API yet for this as of Q2 2026)."""
    event_ts = _ts_or_now(ts)
    desc = f"{systolic}/{diastolic}" + (f" pulse {pulse}" if pulse else "")
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, quantity, unit, estimated_macros_json, created_at, garmin_synced_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                event_ts, "blood_pressure", desc,
                systolic, "mmHg",
                json.dumps({"systolic": systolic, "diastolic": diastolic, "pulse": pulse}),
                utc_now(),
                None if pulse is not None else utc_now(),
            ),
        )
    _renormalize_date(event_ts)
    return f"Logged BP at {event_ts}: {desc}"


@mcp.tool()
def log_hydration(ml: float, ts: Optional[str] = None) -> str:
    """Log fluid intake in milliliters. ts is UTC ISO-8601 (defaults to now).
    Queued for push to Garmin Connect on the next import run if Garmin
    credentials are configured (Google Health/Health Connect has no write
    API for this)."""
    event_ts = _ts_or_now(ts)
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) VALUES (?,?,?,?,?,?)",
            (event_ts, "hydration", f"{_fmt_num(ml)}ml", ml, "ml", utc_now()),
        )
    _renormalize_date(event_ts)
    return f"Logged hydration at {event_ts}: {_fmt_num(ml)}ml"


@mcp.tool()
def log_soreness(
    body_part: str,
    severity: int,
    notes: Optional[str] = None,
    date: Optional[str] = None,
) -> str:
    """Log soreness or a minor injury (severity 1-10) for a body part, e.g.
    log_soreness('left calf', 6, 'tight since yesterday's run'). date defaults to
    today (YYYY-MM-DD). Feeds workout planning — persistent or worsening soreness
    should favour recovery/modification over pushing through."""
    if not 1 <= severity <= 10:
        return "Error: severity must be between 1 and 10"
    event_date = date or _date_or_today(None)
    event_ts = f"{event_date}T12:00:00+00:00"
    desc = f"{body_part}: {severity}/10" + (f" — {notes}" if notes else "")
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) VALUES (?,?,?,?,?,?)",
            (event_ts, "soreness", desc, float(severity), body_part, utc_now()),
        )
    return f"Logged soreness for {event_date}: {desc}"


@mcp.tool()
@_clean_output
def get_correlations(
    days: int = 90,
    lags: Optional[list] = None,
    inputs: Optional[list] = None,
    outputs: Optional[list] = None,
    min_pairs: int = 14,
    method: str = "pearson",
    max_results: int = 20,
) -> dict:
    """Compute lag-shifted correlations between behavior inputs and recovery outputs.
    lag=1 means output measured 1 day after input (e.g. last night's alcohol → this morning's HRV).
    method: 'pearson' or 'spearman'.
    Returns correlations sorted by absolute strength (capped at max_results; n_correlations
    reports the true total) plus a plain-text top_findings summary."""
    from app.analysis import compute_correlations
    with db() as conn:
        return compute_correlations(
            conn,
            inputs=inputs,
            outputs=outputs,
            lags=lags or [0, 1, 2],
            days=days,
            min_pairs=min_pairs,
            method=method,
            max_results=max_results,
        )


@mcp.tool()
def log_rpe(
    rpe: int,
    activity_type: Optional[str] = None,
    notes: Optional[str] = None,
    date: Optional[str] = None,
) -> str:
    """Log perceived exertion (RPE 1–10) for today's workout.
    activity_type: e.g. 'running', 'cycling', 'strength'. date defaults to today (YYYY-MM-DD).
    Use after a workout to capture subjective effort — feeds correlation analysis and
    workout context (e.g. 'yesterday was RPE 8; HRV historically drops after hard efforts')."""
    if not 1 <= rpe <= 10:
        return "Error: rpe must be between 1 and 10"
    event_date = date or _date_or_today(None)
    event_ts = f"{event_date}T23:59:00+00:00"
    desc = f"RPE {rpe}/10" + (f" — {activity_type}" if activity_type else "") + (f": {notes}" if notes else "")
    with db() as conn:
        conn.execute(
            "INSERT INTO manual_logs(ts, type, description, quantity, unit, created_at) VALUES (?,?,?,?,?,?)",
            (event_ts, "rpe", desc, float(rpe), "/10", utc_now()),
        )
    _renormalize_date(event_ts)
    return f"Logged RPE {rpe}/10 for {event_date}" + (f" ({activity_type})" if activity_type else "")


@mcp.tool()
def set_training_goal(metric: str, value: float, unit: Optional[str] = None) -> str:
    """Set a steady-state weekly training target.
    Common metrics: weekly_runs, weekly_volume_km, weekly_strength_sessions, sleep_target_hours,
    lt1_hr (aerobic threshold HR in bpm, from a lab/talk test — Garmin doesn't measure it).
    Examples: set_training_goal('weekly_runs', 3), set_training_goal('weekly_volume_km', 50, 'km')."""
    with db() as conn:
        conn.execute(
            "INSERT INTO training_goals(metric, value, unit, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(metric) DO UPDATE SET value=excluded.value, unit=excluded.unit, updated_at=excluded.updated_at",
            (metric, value, unit, utc_now()),
        )
    return f"Set training goal: {metric} = {_fmt_num(value)}" + (f" {unit}" if unit else "")


@mcp.tool()
def delete_training_goal(metric: str) -> str:
    """Delete a training goal by metric name (e.g. 'weekly_runs', 'weekly_volume_km')."""
    with db() as conn:
        cur = conn.execute("DELETE FROM training_goals WHERE metric=?", (metric,))
    if cur.rowcount == 0:
        return f"No training goal found for '{metric}'"
    return f"Deleted training goal: {metric}"


_NUTRITION_GOAL_METRICS = {
    "protein_g_daily": "g",
    "calories_daily": "kcal",
    "hydration_ml_daily": "mL",
}


@mcp.tool()
def set_nutrition_goal(metric: str, value: float) -> str:
    """Set a daily nutrition target shown on the Today/Nutrition dashboard pages.
    metric must be one of: protein_g_daily, calories_daily, hydration_ml_daily.
    Example: set_nutrition_goal('protein_g_daily', 160)."""
    if metric not in _NUTRITION_GOAL_METRICS:
        return f"Unknown nutrition metric '{metric}'. Valid metrics: {', '.join(_NUTRITION_GOAL_METRICS)}"
    unit = _NUTRITION_GOAL_METRICS[metric]
    with db() as conn:
        conn.execute(
            "INSERT INTO training_goals(metric, value, unit, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(metric) DO UPDATE SET value=excluded.value, unit=excluded.unit, updated_at=excluded.updated_at",
            (metric, value, unit, utc_now()),
        )
    return f"Set nutrition goal: {metric} = {_fmt_num(value)} {unit}"


@mcp.tool()
def delete_nutrition_goal(metric: str) -> str:
    """Delete a nutrition goal by metric name (protein_g_daily, calories_daily, hydration_ml_daily)."""
    if metric not in _NUTRITION_GOAL_METRICS:
        return f"Unknown nutrition metric '{metric}'. Valid metrics: {', '.join(_NUTRITION_GOAL_METRICS)}"
    with db() as conn:
        cur = conn.execute("DELETE FROM training_goals WHERE metric=?", (metric,))
    if cur.rowcount == 0:
        return f"No nutrition goal found for '{metric}'"
    return f"Deleted nutrition goal: {metric}"


@mcp.tool()
@_clean_and_prune
def get_training_goals() -> dict:
    """Return current weekly training targets and upcoming goal events."""
    with db() as conn:
        goal_rows = conn.execute(
            "SELECT metric, value, unit FROM training_goals ORDER BY metric"
        ).fetchall()
        event_rows = conn.execute(
            "SELECT id, date, type, description, goal_description FROM training_events "
            "WHERE status='upcoming' ORDER BY date"
        ).fetchall()
    return {
        "weekly_targets": {r[0]: {"value": r[1], "unit": r[2]} for r in goal_rows},
        "upcoming_events": [
            {"id": r[0], "date": r[1], "type": r[2], "description": r[3], "goal": r[4]}
            for r in event_rows
        ],
    }


_TRAINING_EVENT_TYPES = ("marathon", "half_marathon", "10k", "5k", "triathlon", "cycling_event", "other")


@mcp.tool()
def add_training_event(
    date: str,
    type: str,
    description: str,
    goal_description: Optional[str] = None,
) -> str:
    """Add a goal race or target event.
    type: 'marathon' | 'half_marathon' | '10k' | '5k' | 'triathlon' | 'cycling_event' | 'other'.
    goal_description: e.g. 'sub-4h', 'finish', 'PR'. date is YYYY-MM-DD.
    Only for events the athlete trains toward: the next one drives taper/phase logic.
    Travel, illness, injury or a busy week go in add_disruption instead."""
    if type not in _TRAINING_EVENT_TYPES:
        return (f"Error: type must be one of {', '.join(_TRAINING_EVENT_TYPES)}. "
                "For travel or anything else that disrupts training, use add_disruption.")
    try:
        date_cls.fromisoformat(date)
    except ValueError:
        return f"Error: date must be YYYY-MM-DD, got '{date}'"
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO training_events(date, type, description, goal_description, status, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (date, type, description, goal_description, "upcoming", utc_now()),
        )
        event_id = cur.lastrowid
    return f"Added event #{event_id}: {description} on {date}" + (f" (goal: {goal_description})" if goal_description else "")


@mcp.tool()
@_clean_output
def list_training_events(status: Optional[str] = None) -> list:
    """List training events. status: 'upcoming' | 'completed' | 'cancelled' | None for all."""
    with db() as conn:
        if status:
            rows = conn.execute(
                "SELECT id, date, type, description, goal_description, status, result "
                "FROM training_events WHERE status=? ORDER BY date",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, date, type, description, goal_description, status, result "
                "FROM training_events ORDER BY date"
            ).fetchall()
    return [
        {"id": r[0], "date": r[1], "type": r[2], "description": r[3],
         "goal": r[4], "status": r[5], "result": r[6]}
        for r in rows
    ]


@mcp.tool()
def complete_training_event(event_id: int, result: Optional[str] = None) -> str:
    """Mark a training event as completed.
    result: actual outcome, e.g. '3:52:14', 'DNS', 'finished top-10'."""
    with db() as conn:
        existing = conn.execute(
            "SELECT description FROM training_events WHERE id=?", (event_id,)
        ).fetchone()
        if not existing:
            return f"Error: no event with id {event_id}"
        conn.execute(
            "UPDATE training_events SET status='completed', result=? WHERE id=?",
            (result, event_id),
        )
    return f"Marked event #{event_id} ({existing[0]}) as completed" + (f": {result}" if result else "")


@mcp.tool()
def delete_training_event(event_id: int) -> str:
    """Delete a training event by id."""
    with db() as conn:
        existing = conn.execute(
            "SELECT description FROM training_events WHERE id=?", (event_id,)
        ).fetchone()
        if not existing:
            return f"No training event found with id {event_id}"
        conn.execute("DELETE FROM training_events WHERE id=?", (event_id,))
    return f"Deleted training event #{event_id} ({existing[0]})"


# ── training disruptions ─────────────────────────────────────────────────────
# Shared logic (and the jet lag model) lives in app/travel.py so the dashboard can use
# it without importing this module.

from app import travel as _travel


def _validate_disruption(start_date, end_date, kind, impact) -> Optional[str]:
    """Return an error string, or None when the fields are valid."""
    try:
        start = date_cls.fromisoformat(start_date)
    except (TypeError, ValueError):
        return f"Error: start_date must be YYYY-MM-DD, got '{start_date}'"
    if end_date is not None:
        try:
            end = date_cls.fromisoformat(end_date)
        except (TypeError, ValueError):
            return f"Error: end_date must be YYYY-MM-DD, got '{end_date}'"
        if end < start:
            return f"Error: end_date {end_date} is before start_date {start_date}"
    if kind not in _travel.DISRUPTION_KINDS:
        return f"Error: kind must be one of {', '.join(_travel.DISRUPTION_KINDS)}"
    if impact not in _travel.DISRUPTION_IMPACTS:
        return f"Error: impact must be one of {', '.join(_travel.DISRUPTION_IMPACTS)}"
    return None


def _home_today() -> str:
    """Today's date in HOME_TZ: disruption dates are local, and the server runs in UTC."""
    try:
        tz = ZoneInfo(os.getenv("HOME_TZ", "UTC"))
    except (ZoneInfoNotFoundError, TypeError):
        tz = ZoneInfo("UTC")
    return datetime.now(tz).date().isoformat()


def _jet_lag_summary(conn, disruption_id: int) -> str:
    """One line about the jet lag plan for a flight just saved, or ''."""
    plans = _travel.travel_plans(conn, date_cls.fromisoformat(_home_today()))
    plan = next((p for p in plans if p["disruption_id"] == disruption_id), None)
    if plan is None:
        return ""
    way = "eastward" if plan["shift_h"] > 0 else "westward"
    if plan["antidromic"]:
        way = "the long way round (delaying)"
    line = (f" Jet lag plan: {abs(plan['shift_h']):g}h {way}, from {plan['plan_start']}")
    if plan["expected_adapted_date"]:
        line += f", adjusted by about {plan['expected_adapted_date']}"
    return line + " — see get_jet_lag_plan."


@mcp.tool()
def add_disruption(
    start_date: str,
    description: str,
    kind: str = "travel",
    impact: str = "reduced",
    end_date: Optional[str] = None,
    origin_tz: Optional[str] = None,
    dest_tz: Optional[str] = None,
    depart: Optional[str] = None,
    arrive: Optional[str] = None,
) -> str:
    """Record something that disrupts training over a date range: a flight or trip,
    illness, injury, a busy work week. Unlike a training event it never affects
    taper/phase; get_workout_context shows it while active, up to 14 days ahead, and
    for 3 days after it ends (longer while a jet lag plan still runs).
    Dates are local YYYY-MM-DD. end_date defaults to start_date (a single day), or to
    the arrival date for a flight; pass end_date='open' for something ongoing with no
    known end (e.g. an injury).
    kind: 'travel' | 'illness' | 'injury' | 'work' | 'other'.
    impact: 'no_training' (no session possible) | 'reduced' (short/easy only) |
    'schedule_only' (training is fine, timing or location changes).
    description: facts about the disruption itself, e.g. 'Flight AA93 ZRH→PHL; early
    airport start'. Not a training plan ("Thu easy, Sun long run"): sessions are
    decided fresh each day from the context, impact and jet lag plan, and a plan
    written here goes stale and contradicts them.
    Flights (kind='travel'): also pass origin_tz and dest_tz (IANA names, e.g.
    'Europe/Zurich', 'America/New_York'), depart (local time at the origin) and arrive
    (local time at the destination), both 'YYYY-MM-DDTHH:MM'. One entry per flight leg
    that changes timezone; that enables the jet lag plan (get_jet_lag_plan), which also
    flows into get_workout_context, the daily email and the dashboard."""
    err = _travel.validate_flight(origin_tz, dest_tz, depart, arrive)
    if err:
        return err
    has_flight = origin_tz is not None
    if has_flight and kind != "travel":
        return "Error: flight details only go on kind='travel'"
    if end_date == "open":
        end_date = None
    elif end_date is None:
        end_date = start_date
        if has_flight:
            end_date = max(start_date, arrive[:10])
    err = _validate_disruption(start_date, end_date, kind, impact)
    if err:
        return err
    span = start_date if end_date == start_date else f"{start_date} → {end_date or 'open'}"
    with db() as conn:
        # A client that retries after a transport error would otherwise add a twin.
        dup = conn.execute(
            "SELECT id FROM training_disruptions WHERE start_date=? AND end_date IS ? "
            "AND kind=? AND impact=? AND description=? AND depart_local IS ?",
            (start_date, end_date, kind, impact, description, depart),
        ).fetchone()
        if dup:
            return f"Disruption #{dup[0]} already exists ({kind}, {impact}) {span}: {description}"
        cur = conn.execute(
            "INSERT INTO training_disruptions(start_date, end_date, kind, impact, description, "
            "created_at, origin_tz, dest_tz, depart_local, arrive_local) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (start_date, end_date, kind, impact, description, utc_now(),
             origin_tz, dest_tz, depart, arrive),
        )
        new_id = cur.lastrowid
        summary = _jet_lag_summary(conn, new_id) if has_flight else ""
    return f"Added disruption #{new_id} ({kind}, {impact}) {span}: {description}.{summary}"


@mcp.tool()
@_clean_output
def list_disruptions(include_past: bool = False) -> list:
    """List training disruptions. By default only those still active or upcoming
    (end_date today or later, or open-ended); include_past=True returns all.
    end_date null = ongoing. Flights carry a `flight` object."""
    with db() as conn:
        if include_past:
            rows = conn.execute(
                f"SELECT {_travel.DISRUPTION_COLS} FROM training_disruptions ORDER BY start_date, id"
            ).fetchall()
        else:
            today = _home_today()
            rows = conn.execute(
                f"SELECT {_travel.DISRUPTION_COLS} FROM training_disruptions "
                "WHERE end_date IS NULL OR end_date >= ? ORDER BY start_date, id",
                (today,),
            ).fetchall()
    return [_travel.disruption_row(r) for r in rows]


@mcp.tool()
def amend_disruption(
    disruption_id: int,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    kind: Optional[str] = None,
    impact: Optional[str] = None,
    description: Optional[str] = None,
    origin_tz: Optional[str] = None,
    dest_tz: Optional[str] = None,
    depart: Optional[str] = None,
    arrive: Optional[str] = None,
    clear_flight: bool = False,
) -> str:
    """Change fields of a disruption; omitted fields keep their value.
    end_date='open' makes it open-ended; set an end_date to close an ongoing one.
    Moving start_date without an end_date shifts a dated end by the same number of
    days, so a rescheduled flight or trip keeps its length. Flight fields (origin_tz,
    dest_tz, depart, arrive — see add_disruption) can be changed one at a time, e.g. a
    new departure time; clear_flight=True removes them."""
    with db() as conn:
        row = conn.execute(
            f"SELECT {_travel.DISRUPTION_COLS} FROM training_disruptions WHERE id=?",
            (disruption_id,),
        ).fetchone()
        if not row:
            return f"Error: no disruption with id {disruption_id}"
        cur_ = _travel.disruption_row(row)
        if start_date is not None and end_date is None and cur_["end_date"] is not None:
            try:
                shift = date_cls.fromisoformat(start_date) - date_cls.fromisoformat(cur_["start_date"])
                end_date = (date_cls.fromisoformat(cur_["end_date"]) + shift).isoformat()
            except ValueError:
                pass  # bad start_date: reported by validation below
        new = {
            "start_date": start_date if start_date is not None else cur_["start_date"],
            "end_date": (None if end_date == "open" else end_date) if end_date is not None
                        else cur_["end_date"],
            "kind": kind if kind is not None else cur_["kind"],
            "impact": impact if impact is not None else cur_["impact"],
            "description": description if description is not None else cur_["description"],
        }
        err = _validate_disruption(new["start_date"], new["end_date"], new["kind"], new["impact"])
        if err:
            return err
        old_f = {} if clear_flight else (cur_.get("flight") or {})
        f = {
            "origin_tz": origin_tz if origin_tz is not None else old_f.get("origin_tz"),
            "dest_tz": dest_tz if dest_tz is not None else old_f.get("dest_tz"),
            "depart": depart if depart is not None else old_f.get("depart"),
            "arrive": arrive if arrive is not None else old_f.get("arrive"),
        }
        err = _travel.validate_flight(f["origin_tz"], f["dest_tz"], f["depart"], f["arrive"])
        if err:
            return err
        # A rebooked arrival moves an end date that was tracking the old arrival date.
        if (arrive is not None and end_date is None and old_f.get("arrive")
                and cur_["end_date"] == old_f["arrive"][:10]):
            new["end_date"] = max(new["start_date"], arrive[:10])
        if f["origin_tz"] is not None and new["kind"] != "travel":
            return "Error: flight details only go on kind='travel'"
        conn.execute(
            "UPDATE training_disruptions SET start_date=?, end_date=?, kind=?, impact=?, "
            "description=?, origin_tz=?, dest_tz=?, depart_local=?, arrive_local=? WHERE id=?",
            (new["start_date"], new["end_date"], new["kind"], new["impact"], new["description"],
             f["origin_tz"], f["dest_tz"], f["depart"], f["arrive"], disruption_id),
        )
        summary = _jet_lag_summary(conn, disruption_id) if f["origin_tz"] else ""
    return f"Updated disruption #{disruption_id}.{summary}"


@mcp.tool()
def delete_disruption(disruption_id: int) -> str:
    """Delete a training disruption by id."""
    with db() as conn:
        existing = conn.execute(
            "SELECT description FROM training_disruptions WHERE id=?", (disruption_id,)
        ).fetchone()
        if not existing:
            return f"No disruption found with id {disruption_id}"
        conn.execute("DELETE FROM training_disruptions WHERE id=?", (disruption_id,))
    return f"Deleted disruption #{disruption_id} ({existing[0]})"


@mcp.tool()
@_clean_output
def get_jet_lag_plan(disruption_id: Optional[int] = None) -> dict:
    """Day-by-day jet lag plan for flights logged with add_disruption flight details.
    Without disruption_id: every plan that hasn't finished yet. Each day (local date at
    `tz`) gives target_wake / target_bed, when to seek and avoid bright light,
    caffeine_cutoff, the train_window where exercise helps shift the clock, and notes
    (pre-flight sleep shifts, in-flight sleep). body_clock_offset_h = how far the body
    clock runs ahead (+) or behind (−) local time that morning; remaining_shift_h = how
    much is left. Plans run from a few days before departure (pre-flight sleep shift)
    until the estimated adjustment date; consecutive trips chain, so a return flight
    starts from wherever the outbound trip left the body clock.
    The model estimates the body clock from usual sleep times and standard
    re-entrainment rates (~1h/day eastward, ~1.5h/day westward), assuming the plan is
    followed: it doesn't measure the body clock. `sleep_vs_plan` compares actual wake
    times after arrival with the plan; off_plan=true means the estimate is likely
    optimistic."""
    today = date_cls.fromisoformat(_home_today())
    with db() as conn:
        plans = _travel.travel_plans(conn, today)
        if disruption_id is not None:
            plans = [p for p in plans if p["disruption_id"] == disruption_id]
            if not plans:
                return {"error": f"no jet lag plan for disruption {disruption_id} (not a recent or "
                                 "upcoming flight with flight details, or under a 3h shift)"}
        else:
            plans = [p for p in plans if p["days"] and p["days"][-1]["date"] >= today.isoformat()]
        out = []
        for p in plans:
            item = _travel.public_plan(p)
            tracking = _travel.sleep_vs_plan(conn, p, today)
            if tracking:
                item["sleep_vs_plan"] = tracking
            out.append(item)
    return {"plans": out}


@mcp.tool()
@_clean_and_prune
def get_workout_context(date: Optional[str] = None, hrv_window: int = 7) -> dict:
    """Rich context for workout planning: today's metrics, HRV trend, form (% of chronic load),
    training load status, week progress vs targets, next goal event, yesterday's RPE,
    aerobic efficiency trend, Garmin's suggested workout, recent activities,
    personalized insights from historical correlations, a trailing-window
    illness/physiological-stress signal (RHR/HRV/skin-temp concordance —
    heuristic, not a diagnosis), and three running-specific coaching signals
    ATL/CTL/TSB don't capture: training_monotony_strain (Foster's monotony/
    strain — load variety across the week, not just how much), decoupling_trend
    (aerobic-base trend across recent runs, independent of same-day HRV/sleep),
    and intensity_distribution (real time-in-zone polarization, flagging
    grey-zone drift that whole-session avg-HR would miss). `disruptions` lists
    travel/illness/injury/busy periods that are active, upcoming (14 days) or recently
    ended (3 days) — they shape scheduling, never the training phase."""
    from app.analysis import compute_correlations
    from app.readiness import (
        decoupling_trend_from_db,
        _hrv_method,
        consistency_checks,
        garmin_data_age_days,
        garmin_load_focus_from_db,
        illness_risk_from_db,
        intensity_distribution_from_db,
        load_divergence_from_db,
        readiness_from_db,
        sleep_regularity_from_db,
        training_monotony_strain,
        usual_hrv_method,
    )
    from datetime import date as date_cls, timedelta

    d = _date_or_today(date)
    today_obj = date_cls.fromisoformat(d)
    yesterday = (today_obj - timedelta(days=1)).isoformat()
    week_start = (today_obj - timedelta(days=today_obj.weekday())).isoformat()  # Monday

    with db() as conn:
        today_row = conn.execute(
            """
            SELECT hrv, sleep_score, sleep_duration_min, body_battery_high,
                   stress_avg, training_readiness,
                   acute_training_load, chronic_training_load, training_load_ratio,
                   weight_kg, resting_hr,
                   recovery_hours, sleep_breathing_rate, skin_temp_deviation,
                   hydration_ml, lactate_threshold_hr, lactate_threshold_pace_min_per_km,
                   ftp_watts, sleep_need_min, sleep_need_next_min, sleep_need_baseline_min
            FROM daily_metrics WHERE date=?
            """,
            (d,),
        ).fetchone()

        # Latest zone set on/before d: today's row may not be rebuilt yet at plan time.
        hr_zone_rows = conn.execute(
            """SELECT zone, min_bpm, max_bpm, source FROM hr_zones
               WHERE date = (SELECT MAX(date) FROM hr_zones WHERE date <= ?) ORDER BY zone""",
            (d,),
        ).fetchall()

        recent_soreness_rows = conn.execute(
            "SELECT DATE(ts), unit, quantity, description FROM manual_logs "
            "WHERE type='soreness' AND DATE(ts) > ? AND DATE(ts) <= ? ORDER BY ts DESC",
            ((today_obj - timedelta(days=3)).isoformat(), d),
        ).fetchall()

        # Trend only within one HRV methodology (see readiness._hrv_method): the most
        # recent night's method decides, other-method nights are dropped.
        hrv_rows_all = conn.execute(
            "SELECT date, hrv, source_flags_json FROM daily_metrics WHERE date <= ? AND hrv IS NOT NULL "
            "ORDER BY date DESC LIMIT ?",
            (d, hrv_window * 2),
        ).fetchall()
        hrv_method_today = _hrv_method(hrv_rows_all[0][2]) if hrv_rows_all else None
        hrv_rows = [
            (r[0], r[1]) for r in hrv_rows_all if _hrv_method(r[2]) == hrv_method_today
        ][:hrv_window]

        yest_row = conn.execute(
            "SELECT alcohol_units, caffeine_mg, calories_estimated FROM daily_metrics WHERE date=?",
            (yesterday,),
        ).fetchone()

        yest_rpe_row = conn.execute(
            "SELECT quantity, description FROM manual_logs "
            "WHERE type='rpe' AND DATE(ts)=? ORDER BY ts DESC LIMIT 1",
            (yesterday,),
        ).fetchone()

        sw_row = conn.execute(
            "SELECT workout_type, description, target_duration_min, target_intensity "
            "FROM suggested_workouts WHERE date=? ORDER BY source LIMIT 1",
            (d,),
        ).fetchone()

        act_rows = conn.execute(
            "SELECT date, type, duration_s, avg_hr, distance_m FROM activities "
            "WHERE date <= ? ORDER BY date DESC, start_time DESC LIMIT 7",
            (d,),
        ).fetchall()

        # Week progress
        week_acts = conn.execute(
            "SELECT type, duration_s, distance_m FROM activities WHERE date BETWEEN ? AND ?",
            (week_start, d),
        ).fetchall()

        # Training goals
        goal_rows = conn.execute(
            "SELECT metric, value FROM training_goals"
        ).fetchall()
        goals = {r[0]: r[1] for r in goal_rows}

        # Next upcoming event
        next_event_row = conn.execute(
            "SELECT id, date, type, description, goal_description FROM training_events "
            "WHERE status='upcoming' AND date >= ? ORDER BY date LIMIT 1",
            (d,),
        ).fetchone()

        # Aerobic efficiency: running acts last 56 days (8wk) with HR data
        eff_rows = conn.execute(
            "SELECT date, duration_s, distance_m, avg_hr FROM activities "
            "WHERE type LIKE '%run%' AND distance_m > 1000 AND duration_s > 0 AND avg_hr > 0 "
            "AND date > ? AND date <= ? ORDER BY date DESC",
            ((today_obj - timedelta(days=56)).isoformat(), d),
        ).fetchall()

        try:
            corr_result = compute_correlations(
                conn,
                inputs=["alcohol_units", "caffeine_mg", "rpe"],
                outputs=["hrv", "sleep_score", "stress_avg"],
                lags=[1],
                days=90,
                min_pairs=10,
            )
            correlations = corr_result.get("correlations", [])
        except Exception:
            correlations = []

        readiness = readiness_from_db(conn, d)
        sleep_regularity = sleep_regularity_from_db(conn, d)
        illness_risk = illness_risk_from_db(conn, d)
        monotony_strain = training_monotony_strain(conn, d)
        decoupling_trend = decoupling_trend_from_db(conn, d)
        intensity_distribution = intensity_distribution_from_db(conn, d)
        garmin_load_focus = garmin_load_focus_from_db(conn, d)
        hrv_method_usual = usual_hrv_method(conn, d)
        load_divergence = load_divergence_from_db(conn, d)
        travel_plans = _travel.travel_plans(conn, today_obj)
        disruptions = _travel.disruptions_context(conn, today_obj, travel_plans)
        jet_lag = _travel.jet_lag_context(travel_plans, today_obj)
        # Only meaningful while Garmin is still the configured source: after moving to another
        # provider the old garmin rows would otherwise flag "stale" forever.
        from app.importers.garmin import _configured as _garmin_configured
        garmin_age = garmin_data_age_days(conn, d) if _garmin_configured() else None

    # ── today ────────────────────────────────────────────────────────────────
    today: dict = {}
    if today_row:
        atl = today_row[6]
        ctl = today_row[7]
        ratio = today_row[8]
        today = {
            "hrv": today_row[0],
            "sleep_score": today_row[1],
            "sleep_duration_min": today_row[2],
            "body_battery_high": today_row[3],
            "stress_avg": today_row[4],
            "training_readiness": today_row[5],
            "acute_training_load": atl,
            "chronic_training_load": ctl,
            "training_load_ratio": ratio,
            "weight_kg": today_row[9],
            "resting_hr": today_row[10],
            "recovery_hours": today_row[11],
            "sleep_breathing_rate": today_row[12],
            "skin_temp_deviation": today_row[13],
            "hydration_ml": today_row[14],
            "lactate_threshold_hr": today_row[15],
            "lactate_threshold_pace_min_per_km": today_row[16],
            "ftp_watts": today_row[17],
            "sleep_need_min": today_row[18],
            "sleep_need_next_min": today_row[19],
            "sleep_need_baseline_min": today_row[20],
        }

        # Form as a % of chronic load, not raw CTL - ATL: Garmin's loads are in the
        # hundreds, so a raw difference has no fixed scale to interpret.
        if ctl is not None and atl is not None and ctl > 0:
            today["form_pct"] = round((ctl - atl) / ctl * 100, 1)

        hrv_vals = [r[1] for r in hrv_rows if r[1] is not None]
        if len(hrv_vals) >= 4:
            recent_avg = sum(hrv_vals[:3]) / 3
            older_avg = sum(hrv_vals[3:]) / len(hrv_vals[3:])
            pct = (recent_avg - older_avg) / older_avg if older_avg else 0
            today["hrv_trend"] = "improving" if pct > 0.03 else "declining" if pct < -0.03 else "stable"
            today["hrv_recent_avg"] = round(recent_avg, 1)
        elif hrv_vals:
            today["hrv_trend"] = "insufficient_data"
            today["hrv_recent_avg"] = round(sum(hrv_vals) / len(hrv_vals), 1)

        if ratio is not None:
            today["load_status"] = (
                "detraining" if ratio < 0.8 else
                "maintenance" if ratio < 1.0 else
                "productive" if ratio < 1.3 else
                "slight_overreaching" if ratio < 1.5 else
                "overreaching"
            )
    # Today's Garmin load is often missing in the morning (or there's no daily_metrics row
    # yet); readiness then scores Garmin's latest load, or our estimate. Surface that here
    # too, labelled, so form_pct / load_status aren't blank while readiness shows an ACWR.
    rl = readiness.get("load") if isinstance(readiness, dict) else None
    if rl and today.get("training_load_ratio") is None and rl.get("ratio") is not None:
        r_ = rl["ratio"]
        today["load_source"] = rl["source"]
        today["load_as_of"] = rl.get("as_of")
        today["form_pct"] = rl["form_pct"]
        today["load_status"] = (
            "detraining" if r_ < 0.8 else "maintenance" if r_ < 1.0 else
            "productive" if r_ < 1.3 else "slight_overreaching" if r_ < 1.5 else "overreaching"
        )
    today["readiness"] = readiness
    today["sleep_regularity"] = sleep_regularity
    today["illness_risk"] = illness_risk
    today["training_monotony_strain"] = monotony_strain
    today["decoupling_trend"] = decoupling_trend
    today["intensity_distribution"] = intensity_distribution
    today["garmin_load_focus"] = garmin_load_focus
    today["hr_zones"] = [
        {"zone": r[0], "min_bpm": r[1], "max_bpm": r[2]} for r in hr_zone_rows
    ]
    today["hr_zones_source"] = hr_zone_rows[0][3] if hr_zone_rows else None

    recent_soreness = [
        {"date": r[0], "body_part": r[1], "severity": r[2], "notes": r[3]}
        for r in recent_soreness_rows
    ]

    # ── yesterday ────────────────────────────────────────────────────────────
    yesterday_behavior: dict = {}
    if yest_row:
        yesterday_behavior = {
            "alcohol_units": yest_row[0],
            "caffeine_mg": yest_row[1],
            "calories_estimated": yest_row[2],
        }

    yesterday_rpe = None
    if yest_rpe_row:
        yesterday_rpe = {"rpe": yest_rpe_row[0], "notes": yest_rpe_row[1]}
        yesterday_behavior["rpe"] = yest_rpe_row[0]

    # ── week progress ─────────────────────────────────────────────────────────
    run_types = {"running", "run", "trail_running", "treadmill_running"}
    strength_types = {"strength", "weight", "gym"}
    runs = sum(1 for a in week_acts if (a[0] or "").lower().replace(" ", "_") in run_types
               or "run" in (a[0] or "").lower())
    volume_km = sum((a[2] or 0) / 1000 for a in week_acts
                    if "run" in (a[0] or "").lower())
    strength = sum(1 for a in week_acts if any(s in (a[0] or "").lower()
                   for s in strength_types))

    week_progress: dict = {"runs": runs, "volume_km": round(volume_km, 1), "strength_sessions": strength}
    if "weekly_runs" in goals:
        week_progress["target_runs"] = goals["weekly_runs"]
    if "weekly_volume_km" in goals:
        week_progress["target_km"] = goals["weekly_volume_km"]
    if "weekly_strength_sessions" in goals:
        week_progress["target_strength"] = goals["weekly_strength_sessions"]

    # ── next event ───────────────────────────────────────────────────────────
    next_event = None
    if next_event_row:
        event_date = date_cls.fromisoformat(next_event_row[1])
        days_away = (event_date - today_obj).days
        next_event = {
            "id": next_event_row[0],
            "date": next_event_row[1],
            "type": next_event_row[2],
            "description": next_event_row[3],
            "goal": next_event_row[4],
            "weeks_away": days_away // 7,
            "days_away": days_away,
        }
    # Within two weeks of a race, a load-balance "shortage" is the taper working, not
    # something to fix with extra hard sessions.
    if garmin_load_focus is not None:
        garmin_load_focus["near_race"] = bool(next_event and 0 <= next_event["days_away"] <= 14)

    today["consistency_checks"] = consistency_checks(
        readiness,
        today.get("training_readiness"),
        intensity_distribution,
        garmin_load_focus,
        today.get("hr_zones_source"),
        hrv_method_today=hrv_method_today if today.get("hrv") is not None else None,
        hrv_method_usual=hrv_method_usual,
        load_divergence=load_divergence,
        garmin_data_age_days=garmin_age,
    )

    # ── aerobic efficiency trend ──────────────────────────────────────────────
    aerobic_efficiency = None
    if eff_rows:
        cutoff = (today_obj - timedelta(days=28)).isoformat()
        def _eff(r):
            speed_kmh = (r[2] / 1000) / (r[1] / 3600)
            return speed_kmh / r[3] * 100  # km/h per bpm × 100; higher = more efficient

        recent_effs = [_eff(r) for r in eff_rows if r[0] >= cutoff]
        older_effs = [_eff(r) for r in eff_rows if r[0] < cutoff]
        if recent_effs:
            aerobic_efficiency = {
                "recent_4wk_avg": round(sum(recent_effs) / len(recent_effs), 3),
                "n_activities": len(eff_rows),
            }
            if older_effs:
                prior = sum(older_effs) / len(older_effs)
                aerobic_efficiency["prior_4wk_avg"] = round(prior, 3)
                change = (aerobic_efficiency["recent_4wk_avg"] - prior) / prior if prior else 0
                aerobic_efficiency["trend"] = (
                    "improving" if change > 0.02 else
                    "declining" if change < -0.02 else
                    "stable"
                )
                aerobic_efficiency["change_pct"] = round(change * 100, 1)

    # ── personalized insights ─────────────────────────────────────────────────
    insights = []
    for c in correlations:
        # Only findings that survive the FDR correction; a weak r on a handful of
        # days is indistinguishable from chance and shouldn't read as personal history.
        if abs(c["r"]) < 0.15 or not c.get("significant"):
            continue
        inp, out = c["input"], c["output"]
        yval = yesterday_behavior.get(inp)
        if not yval:
            continue
        direction = "lower" if c["r"] < 0 else "higher"
        insights.append(
            f"You had {yval} {_unit_for(inp)} yesterday. "
            f"Based on {c['n_pairs']} days of history, this is associated with "
            f"{direction} {out} today (r={c['r']})."
        )

    garmin_suggestion = None
    if sw_row:
        garmin_suggestion = {
            "workout_type": sw_row[0],
            "description": sw_row[1],
            "target_duration_min": sw_row[2],
            "target_intensity": sw_row[3],
        }

    recent_activities = [
        {
            "date": r[0],
            "type": r[1],
            "duration_min": round(r[2] / 60) if r[2] else None,
            "avg_hr": r[3],
            "distance_km": round(r[4] / 1000, 2) if r[4] else None,
        }
        for r in act_rows
    ]

    return {
        "date": d,
        "today": today,
        "yesterday_behavior": yesterday_behavior,
        "yesterday_rpe": yesterday_rpe,
        "week_progress": week_progress,
        "next_event": next_event,
        "aerobic_efficiency": aerobic_efficiency,
        "garmin_suggestion": garmin_suggestion,
        "personalized_insights": insights,
        "recent_activities": recent_activities,
        "recent_soreness": recent_soreness,
        "disruptions": disruptions,
        "jet_lag": jet_lag,
    }


@mcp.tool()
def render_daily_email(
    date: str,
    session_type: str,
    headline: str = "",
    distance_line: Optional[str] = None,
    targets: Optional[str] = None,
    cue: Optional[str] = None,
    why: Optional[list[str]] = None,
    heads_up: Optional[list[str]] = None,
    calendar_line: Optional[str] = None,
    weather_line: Optional[str] = None,
) -> dict:
    """Render the daily workout email. Returns {subject, html, text} to pass to the mail
    tool unchanged (subject, htmlBody=html, body=text); never edit the markup.

    The server fills in everything data-derived itself (readiness, sleep, HRV, illness
    risk, week volume, 7-day readiness trend, today's jet lag plan) and owns all HTML, colors and text contrast
    — pass only your own decisions and prose. `date` is required: use the athlete's local
    date, the same one passed to claim_daily_recommendation.

    session_type: easy | easy_strides | long | quality | strength | rest.
    headline: the session, e.g. "10 km easy" (ignored for rest). distance_line: the big
    line, e.g. "10 km · ~60 min". targets: zone/pace line, e.g. "Z2 <low>–<high> bpm" —
    from hr_zones / lactate_threshold_pace, never invented. cue: one-line execution cue.
    why: 2-4 strings, each "Label: text" with label Phase | Recovery | Quality | Week |
    Weather. heads_up: things to discount or double-check. calendar_line: calendar/watch
    note. weather_line: one line starting with a condition emoji.

    Returns {"error": ...} (nothing rendered) for an invalid date or session_type."""
    from app.email_render import SESSION_TYPES, readiness_squares, render_daily_email as _render
    from app.readiness import readiness_from_db

    try:
        day = datetime.strptime(date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return {"error": f"invalid date {date!r}; expected YYYY-MM-DD"}
    if session_type not in SESSION_TYPES:
        return {"error": f"unknown session_type {session_type!r}", "available": sorted(SESSION_TYPES)}

    try:
        ctx = get_workout_context(date)
    except Exception:
        log.exception("render_daily_email: workout context failed")
        ctx = {}

    squares = None
    try:
        with db() as conn:
            scores = [
                readiness_from_db(conn, (day - timedelta(days=i)).isoformat()).get("score")
                for i in range(6, -1, -1)
            ]
        if any(s is not None for s in scores):
            squares = readiness_squares(scores)
    except Exception:
        log.exception("render_daily_email: readiness trend failed")

    return _render(
        ctx,
        session_type=session_type,
        headline=headline,
        distance_line=distance_line,
        targets=targets,
        cue=cue,
        why=why,
        heads_up=heads_up,
        calendar_line=calendar_line,
        weather_line=weather_line,
        trend_squares=squares,
    )


def _unit_for(metric: str) -> str:
    units = {
        "alcohol_units": "units of alcohol",
        "caffeine_mg": "mg of caffeine",
        "rpe": "RPE",
    }
    return units.get(metric, metric)


# ── guide resource ────────────────────────────────────────────────────────────

@mcp.resource("mainspring://guide")
def guide() -> str:
    """Mainspring usage guide — call this at the start of any health or workout conversation."""
    return """# Mainspring — personal health data server

Mainspring stores your Garmin and Google Health data locally, plus manual logs you
add via these tools. It is a **data layer only** — you (Claude) do the reasoning,
planning, and recommendations. The server never fetches weather or sends messages.

---

## Morning planning workflow

0. If this runs from an automation that can fire more than once a day (webhook,
   retries, repeated syncs), call `claim_daily_recommendation()` first and stop
   silently unless it returns `claimed: true`; keep the returned `token`. The claim is a
   2-hour lease: after sending, call `complete_daily_recommendation(token)`; if the
   run fails before sending (or stops because the data isn't ready, e.g. unfinished
   sleep), call `release_daily_recommendation(token)` so a later run can retry — it also
   re-arms the morning webhook, so the next import fires the routine again (until noon). An unfinished claim expires and can be taken over. This is at-least-once,
   not exactly-once: a send that succeeded but whose completion was lost can repeat.

1. Call `get_workout_context()` — one call returns everything needed:
   - today's HRV, sleep, stress, body battery, and `training_readiness` (Garmin's own
     score; device-dependent: it's absent on watches without the Training Readiness
     feature, including many Forerunners. Use `readiness` instead when it's missing)
   - `readiness`: this service's own composite score (0-100, label Primed/Ready/
     Moderate/Low/Rest) blending HRV (7-day rolling average vs your 60-day normal range)
     + day-to-day HRV variability, debt-adjusted sleep (trailing ~10 nights, not just
     last night), resting HR (in SDs of your normal noise), and acute:chronic load —
     independent of Garmin's own training_readiness (a cross-check when the watch has it)
   - HRV trend (improving/stable/declining over 7 days)
   - `form_pct`: form = (CTL − ATL) / CTL as a % (positive = fresh, negative =
     fatigued/building). Scale-free on purpose: Garmin's load units are in the hundreds
   - load_status derived from ATL/CTL ratio
   - yesterday's alcohol, caffeine, calories, and RPE
   - week progress vs weekly targets (runs, km, strength sessions)
   - next goal event with weeks_away
   - aerobic efficiency trend (pace/HR ratio for running, 4-week vs prior 4-week)
   - Garmin's suggested workout for today
   - personalized insights from historical correlations
   - last 7 activities
   - `hr_zones` + `hr_zones_source`: 5-zone HR bands. `"garmin"` = the watch's own
     account zones (what its alerts and time-in-zone use), so quote these in workout
     targets; `"lthr"` (anchored on lactate-threshold HR) and `"hrmax"` (%HRmax of a
     95th-percentile of recent daily peaks, which reads low without recent hard efforts)
     are estimates for when Garmin's zones aren't known yet — quote them loosely. An easy/Z2 run
     means zone 2: below zone 3's floor
   - `consistency_checks`: places where Mainspring's derived signals and Garmin's own
     analysis disagree (empty list = they agree). A `"conflict"` means at least one
     source is wrong: say so in the recommendation and don't act on the disputed
     signal alone — see step 3 rule 0
   - `readiness.load_source`: where the ACWR component's load came from — `garmin` (today's),
     `garmin_prev` (Garmin's latest within 3 days; today's not synced yet — still real), or `self`
     (our own estimate, shown as "Garmin load unavailable — using estimate" and down-weighted).
     Don't call the athlete fresh/detraining on a `self` ACWR alone; a `load_ratio_vs_garmin`
     conflict means the estimate is off — go with Garmin's load
   - `recovery_hours`, `sleep_breathing_rate`, `skin_temp_deviation`, `hydration_ml`,
     `lactate_threshold_hr`/`_pace`, `ftp_watts`, `sleep_need_min` (Garmin's need for the
     night just slept; `sleep_need_next_min` is for tonight) — see the metric table below
   - `sleep_regularity`: night-to-night timing consistency over 14 nights — the Sleep
     Regularity Index when sleep start/end times are available (`method: "sri"`), else
     a bed/wake-time spread score (independent of duration/score; irregular timing
     predicts worse outcomes on its own)
   - `recent_soreness`: soreness/injury logs from the last 3 days
   - `disruptions`: travel, illness, injury or busy periods logged with `add_disruption`,
     split into `active` (covers today, `day_of` = 1 on its first day), `upcoming`
     (starts within 14 days, `days_until`) and `recent` (ended within 3 days,
     `days_since_end`). `end_date: null` = ongoing (open-ended), not missing. `impact`: `no_training` | `reduced` (short/easy only) |
     `schedule_only` (timing/location changes, training itself is fine) — see rule 3
   - `jet_lag.today`: today's entry of a jet lag plan (only for flights logged with
     flight details; see get_jet_lag_plan): target_wake/target_bed, seek_light /
     avoid_light windows, caffeine_cutoff, `train_window` (when exercise helps move the
     body clock the right way), `body_clock_offset_h` (body ahead + / behind − local
     time), `remaining_shift_h`, `day`/`of_days`. `jet_lag.upcoming`: plans starting
     within 3 days (pre-flight sleep shifts start before departure)
   - `training_monotony_strain`: Foster's monotony (mean/SD of trailing-7-day daily
     load) and strain (sum × monotony). `band: "elevated"` means load has been spread
     too evenly across the week — no easy/hard contrast — a distinct overtraining
     risk from form/ACWR, which only look at load magnitude
   - `decoupling_trend`: aerobic decoupling (HR:pace drift within a run) trended across
     the most recent steady runs (interval/fartlek/progression runs are excluded; heat
     also raises drift and isn't corrected for, so discount hot-weather runs). `direction: "worsening"` = aerobic base eroding,
     back off intensity regardless of what HRV/sleep say that morning; `"improving"` =
     base is strengthening, can absorb more intensity
   - `intensity_distribution`: real time-in-zone % across the trailing 14 days, from
     Garmin's per-activity zone data — not whole-session avg HR, which would hide
     interval recoveries inside "moderate". With `model: "lthr_3zone"` the zones are the
     research three-zone model anchored on lactate threshold: easy = below LT1, moderate
     = between LT1 and LTHR (marathon/tempo pace lives here), hard = interval work. Hard
     is classified by session (Garmin's training-effect label: VO2max/anaerobic/sprint →
     their above-LT1 time counts as hard), because HR lags short reps and HR time above
     LTHR undercounts it badly. Even so, hard_pct stays low (a few %), because in short
     reps HR often never reaches LT1 at all — so judge hard work by `sessions.hard`
     (hard sessions in the 14-day window; ~1-2 per week is typical in a build), and use
     the time percentages for the easy vs moderate balance.
   - `garmin_load_focus`: Garmin's own 4-week load split (low aerobic / high aerobic /
     anaerobic), its target ranges, and its verdict (`feedback`, e.g. ANAEROBIC_SHORTAGE,
     HIGH_AEROBIC_SHORTAGE, BALANCED). Load-based and interval-aware, so a useful
     second opinion on "is there enough hard work?"; but "high aerobic" mixes threshold/marathon-pace
     running with VO2max work, so use intensity_distribution for the grey-zone question.
     When `near_race` is true (race within 14 days), a shortage verdict is the taper
     working — do NOT add hard sessions to fix it
     `lt1_source: "estimated"` means LT1 is assumed at 89% of LTHR — the split is very
     sensitive to it, so treat grey_zone_flag as soft and suggest the user set a measured
     value with set_training_goal('lt1_hr', bpm) (talk test: the fastest steady pace
     where full sentences are still easy). `"setting"` = their own measured value. `"garmin_5zone"` is the fallback without an LTHR (Garmin zones 1-2/3/4-5).
     `grey_zone_flag: true` means recent training hasn't been polarized (too much
     moderate-intensity, not enough true easy or true hard) — expect it during a
     marathon-specific block, where race-pace work is moderate by definition

2. Use `get_correlations()` periodically (weekly / when patterns are unclear) to surface
   which behaviours most affect recovery. Results feed the insights in `get_workout_context`.

3. Recommend a workout. Rules that override the list below:
   0. Read `consistency_checks` first. When a check shows two sources disagreeing,
      neither is automatically right: look at the actual recent sessions and
      `intensity_distribution`, and treat Garmin's load focus (interval-aware) as extra
      evidence. In particular, don't cut intensity on `grey_zone_flag` alone while Garmin
      reports a high-aerobic shortage.
   1. Protect quality sessions. In a build (more than ~3 weeks from the goal race),
      plan 1-2 quality sessions per week (threshold, tempo/marathon pace, intervals, or
      a long run with a marathon-pace block). Being under the weekly km target is NEVER
      a reason to replace one with an easy run: volume and intensity are separate
      levers. Only a real red flag (illness_risk red, HRV below −1 SD for several days,
      RPE 8+ yesterday, active soreness, sleep well short of need) moves it — and then
      move it to another day rather than drop it.
   2. Never schedule two quality days back to back; a long run near marathon pace
      counts as one.
   3. Disruptions (`disruptions`) shape the schedule, never the phase: a trip is not a
      race, so it doesn't start a taper or cut the week's quality work. Today `active`
      with impact `no_training` → rest (or optional easy movement); `reduced` → a short
      easy session at most; `schedule_only` → keep the planned session but fit it to the
      day (time, place, treadmill). For `upcoming` ones, place the week's quality
      sessions around them — no quality session on a travel day or the day before an
      early/long travel day — rather than dropping them. For `recent` travel (or
      travel still `active` on day 2+), expect HRV, resting HR, sleep and illness_risk
      to read worse for ~1-3 days, more after overnight or long-haul eastward flights:
      favour easy running then and don't read those dips as illness or overreaching on
      their own. Mention the disruption in the recommendation's reasoning.
      With `jet_lag.today`: put the session inside `train_window` when practical and
      say when (exercise at the wrong body time shifts the clock the wrong way). Keep
      travel and arrival days easy; hold quality sessions until `remaining_shift_h` is
      at most about half the trip's shift, and then schedule them in `train_window`
   Then consider in order:
   a. form_pct: positive → fine to go hard; below about −30% → favour recovery. If `today.load_source`
      is `self`, this is our own estimate — don't use it to justify going hard or adding load
   b. HRV trend: declining → back off intensity; improving → good to build
   c. load_status: overreaching → rest or easy; detraining → safe to add load (not when
      `today.load_source` is `self`: an estimated "detraining" is not evidence)
   d. next_event weeks_away: taper starts ~2–3 weeks out; peak week ~4–6 weeks out
   e. aerobic_efficiency trend: improving = adaptation working. Declining is ambiguous:
      it can mean accumulated fatigue, heat, or too LITTLE intensity (detraining from
      weeks of easy-only running). Check garmin_load_focus and recent quality sessions
      before reading it as "too much stress"; never use it alone to skip a planned
      quality session
   f. yesterday_rpe: 8–10 → likely need easy day regardless of other signals
   g. recent_soreness: an active entry for the muscle group in question outweighs
      good numbers elsewhere — modify or substitute, don't push through it
   h. training_monotony_strain.band == "elevated" and intensity_distribution.
      grey_zone_flag == true together: this week has been all moderate, no contrast —
      push a clearly easy day or a clearly hard day today, not another moderate one
   i. decoupling_trend.direction == "worsening": bias toward easy volume even if
      form/HRV look fine — it's an earlier, run-specific signal they don't carry
   j. illness_risk.level: thresholds are already scaled to this person's own trailing
      variability (not a flat cutoff), so treat the levels as calibrated, not raw noise —
      but weight them by count and same-night concordance, not by label alone. "yellow"
      (a single signal, or several signals spread across different nights) is common
      and NOT a reason on its own to downgrade toward easy/rest — let form/HRV/sleep drive
      the call as usual. Only "red" (2+ signals crossing threshold on the SAME night,
      still active as of today) should bias toward easy/rest, and even then as one input
      among the others above, not an override or a hard veto — it's not a diagnosis, and
      is at least as often explained by poor sleep, heat, dehydration, or ordinary
      training/life stress as by actual illness
   k. Garmin suggestion as a secondary input, not the primary driver

---

## Key metrics — how to interpret them

| Metric | Good | Caution | Act |
|---|---|---|---|
| hrv (see readiness HRV detail: 7-day avg vs 60-day normal) | −0.5 to +1 SD | −0.5 to −1 SD, or well above +1 SD in a heavy block (possible overreaching) | below −1 SD for several days → easy/rest |
| form_pct | −10% to +25% | −30% to −10% | below −30% → high fatigue, rest (form_pct = 1 − training_load_ratio) |
| training_load_ratio | 0.8–1.3 | 1.3–1.5 | >1.5 overreaching |
| sleep_score | >75 | 60–75 | <60 compounds other signals |
| training_readiness (only on watches with the feature; else null — use readiness.score) | >70 | 50–70 | <50 favour recovery |
| readiness.score | ≥65 (Ready/Primed) | 50–65 (Moderate) | <50 → Low/Rest, favour recovery |
| body_battery_high | >70 | 40–70 | <40 suggests poor recovery |
| sleep_regularity.score | >80 | 70–80 (SRI) / 50–80 (spread) | <70 (SRI) / <50 (spread) → timing swinging by hours, a recovery drag on its own |
| sleep_duration_min vs sleep_need_min | at or above need | within ~30 min | >1h short on consecutive nights → sleep is the limiter; Garmin-only (null without a Garmin device), adjusted daily for load/HRV, so a rising need after hard days is expected |
| recovery_hours | 0 (ready now) | a few hours left | still elapsing → favour easy/rest until it hits 0 |
| skin_temp_deviation | near 0°C | ±0.3°C | >0.5°C above baseline → elevated, could be illness, poor sleep, heat, or dehydration — treat other signals cautiously |
| illness_risk.level (RHR, HRV, overnight breathing rate, skin temp vs a 28-day baseline) | green/None | yellow (1 signal, or 2+ non-concordant across the window — informational only, don't act on it alone) | red (2+ signals concordant on the SAME night, still active) → bias toward easy/rest. Not a diagnosis — as often driven by poor sleep, heat, dehydration, or ordinary stress as by illness |
| training_monotony_strain.monotony | ≤1.5 | 1.5–2.0 | >2.0 → "elevated" band, force contrast into the week |
| intensity_distribution.moderate_pct | <20% | 20–30% | >30% → grey_zone_flag, drifted off polarized training |
| decoupling_trend.direction | improving/stable | — | worsening → back off intensity |

Form interpretation: positive = rested/sharp (good for racing or hard efforts).
Negative = accumulated fatigue (fine during a build block, bad near a race). Form of
−30% with a marathon in 2 weeks = needs to taper urgently; going into race day, aim for
roughly +5% to +25%.

---

## Logging tools

| Tool | When to use |
|---|---|
| `log_meal` | any food; include photo estimates with confidence='photo_estimate' |
| `log_caffeine` | coffee, tea, pre-workout; amount_mg optional |
| `log_alcohol` | UK units (1 unit = 8g ethanol; pint ~2.3 units, glass wine ~2 units) |
| `log_weight` | kg; normalizer surfaces into daily_metrics and correlations |
| `log_blood_pressure` | systolic/diastolic/pulse in mmHg |
| `log_rpe` | 1–10 after a workout; feeds next-day correlation insights |
| `log_hydration` | fluid intake in ml; queued for push to Garmin Connect on next import |
| `log_soreness` | body_part + severity 1–10; surfaces in `recent_soreness` for 3 days |
| `log_note` | anything else — sleep quality, stress events (one moment, not a date range) |
| `add_disruption` | a date range that disrupts training: flights/trips, illness, injury, a busy work week — not a training event (see below) |
| `amend_log` / `delete_log` | corrections; use get_logs to find the id |

Log things at the time they happen. Past entries can use the `ts` parameter (UTC ISO-8601)
or `date` parameter (for log_rpe). RPE should be logged same day as the workout.

**Timezone note**: logs are stored in UTC. Always pass `tz` (e.g. `'America/New_York'`)
to `get_logs` so date boundaries are computed in local time, not UTC. Without it, meals
after ~8pm local time appear on the wrong day.

---

## Training goals and events

Set once, update when training focus changes:
```
set_training_goal('weekly_runs', 3)
set_training_goal('weekly_volume_km', 50)
set_training_goal('weekly_strength_sessions', 1)
add_training_event('2026-11-15', 'marathon', 'Berlin Marathon', 'sub-4h')
```

`get_workout_context` automatically picks up the next upcoming event and shows
weeks_away so you can reason about periodization without hard-coded phase rules.

When an event is done: `complete_training_event(id, result='3:52:14')`.

Training events are only for races/targets the athlete trains toward — never log a
flight or trip as one (it would read as a race: taper, `near_race`). Use disruptions,
and keep their descriptions to facts (what, when, constraints), never a day-by-day
training plan — that's decided each morning:
```
add_disruption('2026-12-18', 'Flight ZRH→PHL; early airport start', kind='travel', impact='no_training',
               origin_tz='Europe/Zurich', dest_tz='America/New_York',
               depart='2026-12-18T10:15', arrive='2026-12-18T13:20')
add_disruption('2027-01-04', 'Work offsite, hotel gym only', kind='work', impact='schedule_only', end_date='2027-01-08')
add_disruption('2027-02-01', 'Left knee niggle — no downhills', kind='injury', end_date='open')
```
`list_disruptions()` shows active/upcoming ones; `amend_disruption` (e.g. set an
end_date when an open-ended one clears, or a new departure time) and
`delete_disruption` fix them.

For flights, always pass the flight details (both timezones as IANA names, local
departure and arrival times; one entry per leg that changes timezone). They enable a
jet lag plan for shifts of 3h or more: `get_jet_lag_plan()` returns it day by day, and
`get_workout_context`, the daily email and the dashboard show today's part of it. When
relaying a plan, give the times in the local clock of each day's `tz`, mention the
pre-flight sleep shifts early enough to act on, and say it's an estimate.

---

## Correlation analysis

`get_correlations()` computes Pearson/Spearman correlations between behaviour inputs
(alcohol, caffeine, calories, weight, RPE) and recovery outputs (HRV, sleep score,
resting HR, stress, body battery) at lag 0, 1, and 2 days.

- **lag=1** is the most clinically relevant: last night's behaviour → this morning's recovery
- Outputs are detrended against their own trailing 7-day mean, so r answers "was this
  lower than my recent normal after X", not "was it low during a low month"
- On days the user logged anything, missing caffeine/alcohol counts as 0 (so drinking
  vs not drinking is compared); days with no logs at all are excluded
- Requires `min_pairs=14` (default) — results with fewer data points are suppressed
- Trust `significant` / `q` (false-discovery-rate adjusted across the whole sweep, with
  a sample size adjusted for day-to-day autocorrelation), not |r| alone: a sweep runs
  dozens of tests, and some will look strong by chance. Only mention a non-significant
  result as "no clear signal yet"
- Use `method='spearman'` if you suspect non-linear relationships

Run this when: onboarding to a new conversation, weekly reviews, or when the user asks
"why is my HRV low?" and you want data rather than guesses.

---

## Data sources

- **Garmin** (primary): HRV, sleep, stress, body battery, training readiness, training load,
  VO2max, SpO2, breathing rate, activities, suggested workouts — imported hourly
- **Google Health** (secondary): activities, step counts — imported hourly
- **Manual logs**: meals, caffeine, alcohol, weight, BP, RPE, notes — via these tools
- Normalization runs after each import; `daily_metrics` is rebuilt from raw sources

If a metric shows None, the device hasn't synced yet for that day or the API returned
no data. Garmin data often arrives 1–2 hours after waking/syncing.

---

## Source preferences

`get_source_config()` shows which source wins per metric. Override with
`set_source_preference('hrv', 'garmin')`. Default priority: garmin → google_health.
"""


# ── run sync tools off the event loop ─────────────────────────────────────────
#
# FastMCP calls sync tool functions inline on the event loop (no thread), so a
# slow query — or a write waiting up to busy_timeout (5min) behind an import's
# write lock — froze the whole process: other tool calls, /healthz (Fly then
# marked the machine unhealthy), admin routes. Swap each sync tool's fn for an
# async wrapper that runs it in a worker thread. Schemas are already derived
# from the original signature, so they're unchanged. db() opens a connection per
# call, so threads share nothing.

def _offload_sync_tools(server: FastMCP) -> None:
    for tool in server._tool_manager._tools.values():
        if tool.is_async:
            continue

        def make(fn):
            @functools.wraps(fn)
            async def run_in_thread(*args, **kwargs):
                return await asyncio.get_running_loop().run_in_executor(
                    _TOOL_POOL, functools.partial(fn, *args, **kwargs)
                )
            return run_in_thread

        tool.fn = make(tool.fn)
        tool.is_async = True


_offload_sync_tools(mcp)


# ── ASGI app ─────────────────────────────────────────────────────────────────

def build_mcp_app():
    """
    Return an ASGI app suitable for mounting at /mcp.
    If no password is configured, returns None (caller skips the mount).
    The shared Mainspring password is the login for the OAuth authorization page.
    """
    if not auth.configured(auth.MCP):
        return None
    return mcp.streamable_http_app()
