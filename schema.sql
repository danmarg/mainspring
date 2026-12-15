-- Baseline schema — applied on every startup via executescript (all statements are idempotent).

PRAGMA journal_mode=WAL;

-- append-only landing zone: the untouched upstream response for every fetch.
-- Never updated, only inserted. All parsing is replayable from here.
CREATE TABLE IF NOT EXISTS raw_import_payloads (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  source       TEXT NOT NULL,        -- 'garmin' | 'google_health' | ...
  endpoint     TEXT NOT NULL,        -- which API call produced this payload
  date         TEXT,                 -- health date this payload covers, if applicable
  payload_json TEXT NOT NULL,        -- verbatim upstream response
  fetched_at   TEXT NOT NULL         -- UTC ISO-8601
);

-- source-agnostic scalar biometrics: every daily metric from every source
CREATE TABLE IF NOT EXISTS raw_daily_metrics (
  date       TEXT NOT NULL,
  source     TEXT NOT NULL,          -- 'garmin' | 'google_health' | ...
  metric     TEXT NOT NULL,          -- 'resting_hr' | 'hrv' | 'sleep_score' | ...
  value      REAL,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY (date, source, metric)
);

-- per-metric canonical source preference (absent row = fall back to DEFAULT_SOURCE_PRIORITY)
CREATE TABLE IF NOT EXISTS source_config (
  metric           TEXT PRIMARY KEY,
  canonical_source TEXT NOT NULL
);

-- per-source activity tables (structured, not EAV — too many fields)
CREATE TABLE IF NOT EXISTS garmin_activities (
  activity_id               TEXT PRIMARY KEY,
  date                      TEXT,
  start_time                TEXT,
  type                      TEXT,
  duration_s                INTEGER,
  distance_m                REAL,
  avg_hr                    INTEGER,
  max_hr                    INTEGER,
  training_effect_aerobic   REAL,
  training_effect_anaerobic REAL,
  calories                  INTEGER,
  decoupling_pct            REAL,   -- aerobic decoupling: % HR:pace drift, first half vs second half
  raw_json                  TEXT,
  fetched_at                TEXT
);

-- per-activity HR time-in-zone (seconds), fetched alongside decoupling for
-- qualifying runs. zone numbers/boundaries are Garmin's own account config,
-- not our derived hr_zones table. Powers intensity_distribution_from_db.
CREATE TABLE IF NOT EXISTS activity_hr_zones (
  activity_id TEXT NOT NULL,
  zone        INTEGER NOT NULL,
  seconds     REAL,
  low_bpm     REAL,  -- Garmin's lower bound for this zone at the time (zoneLowBoundary)
  PRIMARY KEY (activity_id, zone)
);

CREATE TABLE IF NOT EXISTS google_health_activities (
  activity_id TEXT PRIMARY KEY,
  date        TEXT,
  start_time  TEXT,
  type        TEXT,
  duration_s  INTEGER,
  distance_m  REAL,
  avg_hr      REAL,
  calories    REAL,
  raw_json    TEXT,
  fetched_at  TEXT NOT NULL
);

-- normalized, deduped activities for analysis/Datasette
CREATE TABLE IF NOT EXISTS activities (
  id                        INTEGER PRIMARY KEY AUTOINCREMENT,
  date                      TEXT,
  start_time                TEXT,
  type                      TEXT,
  duration_s                INTEGER,
  distance_m                REAL,
  avg_hr                    INTEGER,
  max_hr                    INTEGER,
  calories                  INTEGER,
  decoupling_pct            REAL,
  canonical_source          TEXT,
  garmin_activity_id        TEXT,
  google_health_activity_id TEXT
);

-- Garmin daily workout recommendation
CREATE TABLE IF NOT EXISTS suggested_workouts (
  date                TEXT NOT NULL,
  source              TEXT NOT NULL,
  workout_type        TEXT,
  description         TEXT,
  target_duration_min REAL,
  target_intensity    TEXT,
  raw_json            TEXT,
  fetched_at          TEXT NOT NULL,
  PRIMARY KEY (date, source)
);

-- intraday HR: 2-min native Garmin intervals averaged to 1-min buckets (~720 rows/day)
CREATE TABLE IF NOT EXISTS intraday_hr (
  ts     TEXT NOT NULL,   -- UTC ISO-8601 second precision, e.g. 2026-07-12T04:00:00Z
  source TEXT NOT NULL,
  bpm    REAL NOT NULL,
  PRIMARY KEY (ts, source)
);

-- intraday stress: 3-min native Garmin intervals; -1/-2 (unmeasured/activity) excluded
CREATE TABLE IF NOT EXISTS intraday_stress (
  ts     TEXT NOT NULL,   -- UTC ISO-8601 second precision
  source TEXT NOT NULL,
  stress REAL NOT NULL,
  PRIMARY KEY (ts, source)
);

-- intraday HRV (RMSSD): Fitbit sleep-night samples via Google Health Connect (~5-min resolution)
-- HRV4Training morning readings also land here when RMSSD is available
CREATE TABLE IF NOT EXISTS intraday_hrv (
  ts     TEXT NOT NULL,   -- UTC ISO-8601 second precision
  source TEXT NOT NULL,
  rmssd  REAL NOT NULL,
  PRIMARY KEY (ts, source)
);

-- manual logs written by Claude via MCP tools
CREATE TABLE IF NOT EXISTS manual_logs (
  id                    INTEGER PRIMARY KEY AUTOINCREMENT,
  ts                    TEXT NOT NULL,        -- event time, UTC ISO-8601
  type                  TEXT NOT NULL,        -- 'meal' | 'caffeine' | 'alcohol' | 'note'
  description           TEXT,
  quantity              REAL,
  unit                  TEXT,
  estimated_calories    INTEGER,
  estimated_macros_json TEXT,                 -- {"protein_g":…, "carbs_g":…, "fat_g":…}
  confidence            TEXT,                 -- 'photo_estimate' | 'user_confirmed' | ...
  created_at            TEXT NOT NULL,        -- UTC ISO-8601, when logged (vs. when it happened)
  garmin_synced_at      TEXT                  -- UTC ISO-8601 when pushed (or marked not-applicable); NULL = pending push
);

-- per-day timezone, derived from device data (GPS / local offset in raw payloads)
CREATE TABLE IF NOT EXISTS day_timezone (
  date   TEXT PRIMARY KEY,
  tz     TEXT NOT NULL,    -- IANA zone or fixed offset
  source TEXT NOT NULL     -- 'garmin_activity' | 'garmin_sleep' | 'home_default' | ...
);

-- normalized wide view rebuilt by normalization job after each import
CREATE TABLE IF NOT EXISTS daily_metrics (
  date                 TEXT PRIMARY KEY,
  resting_hr           REAL,
  hrv                  REAL,
  sleep_score          REAL,
  sleep_duration_min   REAL,
  sleep_deep_min       REAL,
  sleep_rem_min        REAL,
  sleep_light_min      REAL,
  body_battery_high    REAL,
  body_battery_low     REAL,
  stress_avg           REAL,
  training_readiness   REAL,
  vo2max               REAL,
  steps                REAL,
  active_zone_minutes  REAL,
  spo2_avg             REAL,
  breathing_rate       REAL,
  caffeine_mg          REAL,
  alcohol_units        REAL,
  calories_estimated   REAL,
  source_flags_json    TEXT,   -- {"metric": "source_used", ...}
  weight_kg            REAL,
  acute_training_load  REAL,
  chronic_training_load REAL,
  training_load_ratio  REAL,
  bp_systolic          REAL,
  bp_diastolic         REAL,
  bp_pulse             REAL,
  rpe                  REAL,
  skin_temp_deviation  REAL,  -- deg C vs personal baseline, illness/cycle-shift signal
  hydration_ml         REAL,
  max_hr               REAL,  -- observed max HR for the day; feeds hr_zones
  lactate_threshold_hr REAL,
  lactate_threshold_pace_min_per_km REAL,
  ftp_watts            REAL,  -- cycling functional threshold power
  sleep_breathing_rate REAL,  -- overnight-only respiration, distinct from all-day breathing_rate
  recovery_hours       REAL,  -- estimated hours until ready for hard training again
  sleep_need_min       REAL,  -- Garmin's adjusted sleep need for the night ending on this date
  sleep_need_next_min  REAL,  -- ...and for the night after it, computed that morning
  sleep_need_baseline_min REAL -- Garmin's learned baseline sleep need, before adjustments
);

-- personalized HR zone boundaries per day (see resolve_hr_zones in app/normalize.py):
-- Garmin's own account zones when known, else LTHR-anchored, else %HRmax of a robust max
CREATE TABLE IF NOT EXISTS hr_zones (
  date    TEXT NOT NULL,
  source  TEXT NOT NULL,   -- 'garmin' | 'lthr' | 'hrmax' ('derived' = legacy %HRmax rows)
  zone    INTEGER NOT NULL,-- 1-5
  min_bpm REAL,
  max_bpm REAL,
  PRIMARY KEY (date, source, zone)
);

-- Google Health API OAuth token storage (single row, id=1 enforced by CHECK)
CREATE TABLE IF NOT EXISTS google_health_oauth (
  id            INTEGER PRIMARY KEY CHECK (id = 1),
  access_token  TEXT NOT NULL,
  refresh_token TEXT NOT NULL,
  expires_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

-- audit log for import runs
CREATE TABLE IF NOT EXISTS import_runs (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  source        TEXT NOT NULL,
  started_at    TEXT,
  finished_at   TEXT,
  status        TEXT,
  rows_upserted INTEGER,
  error         TEXT
);

-- MCP OAuth 2.1 tables (single-user)
CREATE TABLE IF NOT EXISTS mcp_oauth_clients (
  client_id   TEXT PRIMARY KEY,
  client_json TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_pending_auth (
  session_id  TEXT PRIMARY KEY,
  client_id   TEXT NOT NULL,
  params_json TEXT NOT NULL,
  expires_at  REAL NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_auth_codes (
  code       TEXT PRIMARY KEY,
  code_json  TEXT NOT NULL,
  expires_at REAL NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_access_tokens (
  token      TEXT PRIMARY KEY,
  token_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_refresh_tokens (
  token      TEXT PRIMARY KEY,
  token_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

-- steady-state weekly training targets
CREATE TABLE IF NOT EXISTS training_goals (
  metric     TEXT PRIMARY KEY,
  value      REAL NOT NULL,
  unit       TEXT,
  updated_at TEXT NOT NULL
);

-- tracks which dates have had the morning webhook sent (prevents duplicate fires)
CREATE TABLE IF NOT EXISTS morning_webhooks (
  date    TEXT PRIMARY KEY,
  sent_at TEXT NOT NULL
);


-- audit trail for learned alertness-model parameters. Results are suggestions;
-- the dashboard keeps its current parameter until a user explicitly applies one.
CREATE TABLE IF NOT EXISTS model_calibration_runs (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  model          TEXT NOT NULL,
  started_at     TEXT NOT NULL,
  finished_at    TEXT,
  status         TEXT NOT NULL, -- running | suggested | insufficient | error
  n_labels       INTEGER,
  best_tau_hours REAL,
  log_likelihood REAL,
  auc            REAL,
  details_json   TEXT,
  error          TEXT
);

CREATE INDEX IF NOT EXISTS idx_model_calibration_runs_model_started
  ON model_calibration_runs(model, started_at DESC);

-- goal races / training events
CREATE TABLE IF NOT EXISTS training_events (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  date             TEXT NOT NULL,
  type             TEXT NOT NULL,
  description      TEXT NOT NULL,
  goal_description TEXT,
  status           TEXT NOT NULL DEFAULT 'upcoming',
  result           TEXT,
  created_at       TEXT NOT NULL
);

-- date ranges that disrupt training (travel, illness, injury, busy work weeks).
-- Kept apart from training_events so a flight never reads as a race (taper,
-- near_race) and so planning sees them ahead of time and for a few days after.
-- Dates are local health dates; end_date NULL = open-ended (still ongoing).
CREATE TABLE IF NOT EXISTS training_disruptions (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  start_date  TEXT NOT NULL,
  end_date    TEXT,
  kind        TEXT NOT NULL,  -- travel | illness | injury | work | other
  impact      TEXT NOT NULL,  -- no_training | reduced | schedule_only
  description TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  -- flight details (travel only, all four or none): IANA zones, and naive local
  -- 'YYYY-MM-DDTHH:MM' times, departure in origin_tz and arrival in dest_tz.
  -- They drive the jet lag plan (app/travel.py).
  origin_tz    TEXT,
  dest_tz      TEXT,
  depart_local TEXT,
  arrive_local TEXT
);

CREATE INDEX IF NOT EXISTS idx_training_disruptions_start
  ON training_disruptions(start_date);

-- diagnostic record of every MCP tool call: when transport-level flakiness
-- causes a client to perceive an error and retry a non-idempotent write (see
-- the manual_logs duplicate-write investigation), this is the durable trail
-- that survives Fly's short-lived log buffer. Short retention — this is a
-- debugging aid, not an audit log.
CREATE TABLE IF NOT EXISTS tool_call_log (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  ts             TEXT NOT NULL,   -- UTC ISO-8601, call start
  tool           TEXT NOT NULL,
  arguments_json TEXT,
  duration_ms    REAL,
  outcome        TEXT NOT NULL,   -- 'ok' | 'error'
  error          TEXT,
  result_repr    TEXT             -- truncated repr of the return value, for 'ok' calls
);

CREATE INDEX IF NOT EXISTS idx_tool_call_log_tool_ts ON tool_call_log(tool, ts DESC);

-- One row per (date, kind) once a daily recommendation has been claimed. The INSERT is
-- atomic, so when the routine's webhook fires more than once (retries, repeated syncs)
-- only the first run proceeds — a "has an email gone out today?" check can't do that,
-- since concurrent runs all pass it before any of them sends.
-- The claim is a lease owned by `token`: if the owner dies before setting completed_at,
-- the claim becomes takeable once lease_expires_at passes, and only the current token can
-- release or complete it. (Added columns are also applied by db._add_missing_columns.)
CREATE TABLE IF NOT EXISTS recommendation_claims (
  date             TEXT NOT NULL,
  kind             TEXT NOT NULL,
  claimed_at       TEXT NOT NULL,
  note             TEXT,
  token            TEXT,
  lease_expires_at TEXT,
  completed_at     TEXT,
  PRIMARY KEY (date, kind)
);
