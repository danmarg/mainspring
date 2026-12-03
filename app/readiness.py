"""
Readiness score and energy curve — shared between dashboard and MCP server.

━━━ Readiness score ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Weighted composite of six signals (weights in compute_readiness):

HRV: 7-day rolling lnRMSSD vs a 60-day normal range (35%)
  A single night's HRV is noisy; the 7-day rolling mean of ln(RMSSD), read
  against the athlete's own normal range (60-day mean, in units of its SD —
  the "smallest worthwhile change" is ~0.5 SD), is the recommended way to act
  on it. Scored as a band rather than "higher is better": a drop below the
  normal range is the classic fatigue signal, but HRV well *above* it during
  heavy training can also mean overreaching (parasympathetic hyperactivity),
  so it's mildly discounted instead of rewarded. Falls back to today vs the
  7-day mean until there's enough history for a baseline.
  Reference: Plews, D.J. et al. (2012). "Heart rate variability in elite
  triathletes, is variation in variability the key to effective training?
  A case comparison." Int J Sports Physiol Perform, 7(4), 327-336.
  Reference: Plews, D.J. et al. (2013). "Training adaptation and heart rate
  variability in elite endurance athletes: opening the door to effective
  monitoring." Sports Med, 43(9), 773-781.
  Reference: Le Meur, Y. et al. (2013). "Evidence of parasympathetic
  hyperactivity in functionally overreached athletes." Med Sci Sports
  Exerc, 45(11), 2061-2071.

  Folded into this component: the day-to-day *variability* of HRV, measured
  as the standard deviation of ln(RMSSD) across the same trailing 7 nights.
  A rising CV is itself a marker of autonomic stress/overreaching independent
  of the mean — two athletes with the same 7-day average HRV can be in very
  different states depending on how noisy the nightly values are. Applied as
  a penalty on top of the ratio score once CV exceeds a typical healthy
  range (~8%), capped so it can't zero out the component on its own.
  Reference: Plews, D.J. et al. (2013). "Evaluating training adaptation with
  heart-rate measures: a methods comparison." Int J Sports Physiol Perform,
  8(6), 688-691.
  Reference: Buchheit, M. (2014). "Monitoring training status with HR
  measures: do all roads lead to Rome?" Front Physiol, 5, 73.

Sleep debt (25%)
  Rather than reading last night's score in isolation, this is an
  exponentially-weighted average of sleep scores over the trailing ~10
  nights (half-life 2.5 nights), so a run of poor nights still weighs on
  today's readiness even after a single good one — cumulative sleep debt
  dissipates gradually rather than resetting to zero at each good night.
  Reference: Fullagar, H.H.K. et al. (2015). "Sleep and athletic
  performance: the effects of sleep loss on exercise performance, and
  physiological and cognitive responses to exercise." Sports Med, 45(2),
  161-186.
  Per-night scores are passed as-is from Garmin/Fitbit sleep staging
  algorithms, calibrated against polysomnography. When no vendor score is
  available for a day, normalize.py synthesizes one from
  duration/efficiency/deep%/rem%, calibrated against 171 days of
  overlapping Garmin+Google Health data (~5.5 MAE, see
  synthesize_sleep_score in app/normalize.py).

Resting HR vs baseline (15%)
  Elevated morning resting HR is an established marker of incomplete recovery
  and autonomic stress. Scored in units of the athlete's own day-to-day SD
  (28-day window), so a 1-2 bpm wobble within normal noise doesn't swing the
  score; falls back to a ratio until there's enough history.
  Reference: Coote, J.H. (2010). "Recovery of heart rate following intense
  dynamic exercise." Exp Physiol, 95(3), 431-440.

Training load: acute:chronic ratio (25%)
  ATL/CTL. One component, not two: form expressed scale-free, (CTL−ATL)/CTL,
  is exactly 1 − ACWR, so scoring TSB alongside ACWR counted the same number
  twice — and raw TSB (CTL − ATL) isn't scale-free at all: Garmin's loads are
  in the hundreds, so the TrainingPeaks-style ±25 bands pinned it at 0 or 100.
  Form % is still reported in the detail. Scores best slightly fresh (0.85-0.95),
  neutral when building in the 0.8-1.3 sweet spot, high side penalized more
  steeply. Like every baseline-relative component, "at your normal" scores
  NEUTRAL_SCORE (65), so an ordinary day reads "Ready", not "Primed". ACWR is contested (mathematical coupling of acute
  into chronic; weak causal evidence for injury), so the self-computed
  fallback is down-weighted (SELF_LOAD_WEIGHT) and uses Garmin's own windows
  (7-day vs 28-day mean) so the bands mean the same thing; Garmin's latest
  load within 3 days is preferred to it.
  Reference: Gabbett, T.J. (2016). "The training-injury prevention paradox:
  should athletes be training smarter and harder?" Br J Sports Med, 50(5),
  273-280.
  Reference: Williams, S. et al. (2017). "Better way to determine the
  acute:chronic workload ratio?" Br J Sports Med, 51(3), 209-210.
  Reference: Impellizzeri, F.M. et al. (2020). "Acute:chronic workload ratio:
  conceptual issues and fundamental pitfalls." Int J Sports Physiol Perform,
  15(6), 907-913.

━━━ Energy / alertness curve ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Two-process model: alertness(t) = f(C(t), S(t)) where:

  C(t) — circadian process: the ~24h oscillation driven by the suprachiasmatic
          nucleus (SCN). Modeled as a cosine peaking at 15:00 (typical
          chronotype). Shifts the alert zone into the afternoon and creates the
          characteristic post-lunch dip and evening wake-maintenance zone.
          Reference: Daan, S., Beersma, D.C.M. & Borbély, A.A. (1984).
          "Timing of human sleep: recovery process gated by a circadian
          pacemaker." Am J Physiol, 246(2), R161-R183.

  S(t) — homeostatic sleep pressure: adenosine accumulates in the brain during
          waking and is cleared during sleep. Modeled as exponential rise toward
          saturation, with time constant 16h (Achermann & Borbély 2003).
          Starting level s0 is raised when sleep quality is poor (worse sleep
          = more residual pressure at wake).
          Reference: Borbély, A.A. (1982). "A two process model of sleep
          regulation." Hum Neurobiol, 1(3), 195-204.
          Reference: Achermann, P. & Borbély, A.A. (2003). "Mathematical
          models of sleep regulation." Front Biosci, 8, s683-693.

  Caffeine — delays adenosine clearance by competitively binding A1/A2A
             receptors. Effect modeled as a reduction in S proportional to
             dose (reference dose 200mg), ramping over 45 min and decaying with
             5h half-life (matching caffeine plasma half-life in most adults).
             Reference: Nehlig, A., Daval, J.L. & Debry, G. (1992). "Caffeine
             and the central nervous system: mechanisms of action, biochemical,
             metabolic and psychostimulant effects." Brain Res Rev, 17(2),
             139-170.
             Reference: Lovallo, W.R. et al. (2006). "Caffeine stimulation of
             cortisol secretion across the waking hours in relation to caffeine
             intake levels." Psychosom Med, 68(5), 734-739.

  Exercise — post-workout sympathetic arousal (catecholamine release,
             elevated core temperature) suppresses perceived sleepiness for
             1-3h after session end. Effect scales with intensity (RPE or
             avg-HR proxy) and decays with 90-min half-life. Morning workouts
             therefore provide a sustained alertness boost into mid-morning;
             evening workouts delay the evening decline.
             Reference: Youngstedt, S.D. (2005). "Effects of exercise on
             sleep." Clin Sports Med, 24(2), 355-365.
             Reference: Kline, C.E. et al. (2010). "The effect of exercise
             intensity on sleep in young women." Eur J Appl Physiol,
             110(2), 389-397.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import statistics
from datetime import date, timedelta


def _trimp_k() -> float:
    """Banister TRIMP's exponential weighting: 1.92 for men, 1.67 for women
    (Morton, Fitz-Clarke & Banister 1990). Set ATHLETE_SEX=female to use the latter."""
    return 1.67 if os.getenv("ATHLETE_SEX", "").strip().lower().startswith("f") else 1.92


def _ln_rmssd_cv(daily_hrv_values: list[float]) -> float | None:
    """
    Day-to-day HRV variability: SD of ln-transformed daily RMSSD values across
    a trailing window, expressed as a fraction (0.08 = 8%). ln-transforming
    first normalizes RMSSD's right-skewed distribution so the SD approximates
    a coefficient of variation (Plews et al. 2013; Buchheit 2014).

    Needs >=4 nights to be meaningful; returns None otherwise.
    """
    values = [v for v in daily_hrv_values if v and v > 0]
    if len(values) < 4:
        return None
    logs = [math.log(v) for v in values]
    mean = sum(logs) / len(logs)
    variance = sum((x - mean) ** 2 for x in logs) / len(logs)
    return math.sqrt(variance)


def _sleep_debt_score(nights: list[tuple[str, float]], half_life_days: float = 2.5) -> float | None:
    """
    Exponentially-weighted average of sleep scores over recent nights, most
    recent night weighted heaviest. A run of poor nights still drags this
    down even after one good night, unlike reading last night's score alone
    (Fullagar et al. 2015 on cumulative sleep debt).

    Args:
        nights: list of (date_str, score) sorted ascending by date (oldest first).
        half_life_days: days for a night's influence to decay by half.
    """
    scored = [(d, s) for d, s in nights if s is not None]
    if not scored:
        return None
    scored.sort(key=lambda x: x[0])
    most_recent = date.fromisoformat(scored[-1][0])

    total_weight = 0.0
    weighted_sum = 0.0
    for d_str, score in scored:
        days_ago = (most_recent - date.fromisoformat(d_str)).days
        weight = 0.5 ** (days_ago / half_life_days)
        weighted_sum += score * weight
        total_weight += weight

    return weighted_sum / total_weight if total_weight > 0 else None


MIN_MAX_HR_OBSERVATIONS = 20  # ~3 weeks of daily peaks


def robust_max_hr(conn: sqlite3.Connection, date_str: str, todays_max_hr: float | None = None,
                  window_days: int = 180, min_credible: float = 150.0,
                  min_observations: int = MIN_MAX_HR_OBSERVATIONS) -> float | None:
    """Spike-resistant estimate of max HR: the 95th percentile of daily max_hr over the
    trailing window, or None without a credible peak (>= min_credible) or with fewer than
    min_observations days of data. With few points the 95th percentile *is* the maximum
    (five days -> the fifth-highest value), so one sensor spike would set the estimate;
    better no estimate than a falsely confident one.

    This is an *estimate*, not a measured physiological max. A percentile resists single
    optical/strap spikes, but it also reads low for an athlete who rarely trains hard
    (true max 190, 95th-percentile daily peak 172), so anything derived from it should be
    presented as approximate. todays_max_hr stands in for date_str's own row when the
    caller is mid-rebuild and that row isn't committed yet."""
    if todays_max_hr is None:
        rows = conn.execute(
            "SELECT max_hr FROM daily_metrics WHERE date<=? AND date>=date(?, ?) AND max_hr IS NOT NULL",
            (date_str, date_str, f"-{window_days} days"),
        ).fetchall()
        values = sorted(r[0] for r in rows)
    else:
        rows = conn.execute(
            "SELECT max_hr FROM daily_metrics WHERE date<? AND date>=date(?, ?) AND max_hr IS NOT NULL",
            (date_str, date_str, f"-{window_days} days"),
        ).fetchall()
        values = sorted([r[0] for r in rows] + [todays_max_hr])
    if len(values) < min_observations:
        return None
    peak = values[min(len(values) - 1, math.ceil(0.95 * (len(values) - 1)))]
    return float(peak) if peak >= min_credible else None


def hr_ceiling(conn: sqlite3.Connection, date_str: str) -> float:
    """HR ceiling for HRR-based load: robust_max_hr, falling back to 190 when there's no
    credible peak on record. The latest day's max_hr is often an easy/rest day at
    ~105-115 bpm, which collapses heart-rate reserve and pins every session to the top
    weight; a raw 180-day max would let one optical-sensor spike set the ceiling for half
    a year."""
    return robust_max_hr(conn, date_str) or 190.0


_hr_ceiling = hr_ceiling  # back-compat alias


def _daily_trimp(
    conn: sqlite3.Connection, start_date: str, end_date: str, resting_hr: float, max_hr: float
) -> dict[str, float]:
    """
    Per-day Banister TRIMP summed across activities in [start_date, end_date], using
    each activity's avg_hr/duration_s against a single trailing resting/max HR (we
    don't retain per-activity HR streams, so this is coarser than
    trimp_from_hr_samples's sample-level HRR weighting, but same underlying formula).
    """
    rows = conn.execute(
        """SELECT date, avg_hr, duration_s FROM activities
           WHERE date >= ? AND date <= ? AND avg_hr IS NOT NULL AND duration_s IS NOT NULL""",
        (start_date, end_date),
    ).fetchall()
    daily: dict[str, float] = {}
    if max_hr <= resting_hr:
        return daily
    reserve = max_hr - resting_hr
    k = _trimp_k()
    for d, avg_hr, duration_s in rows:
        hrr = min(1.0, max(0.0, (avg_hr - resting_hr) / reserve))
        trimp = (duration_s / 60.0) * hrr * math.exp(k * hrr)
        daily[d] = daily.get(d, 0.0) + trimp
    return daily


def _rolling_mean_load(daily_trimp: dict[str, float], as_of: date, start_days_ago: int,
                       end_days_ago: int) -> float:
    """Mean daily load over [as_of - (end-1), as_of - start] — rest days count as zero."""
    total = sum(
        daily_trimp.get((as_of - timedelta(days=i)).isoformat(), 0.0)
        for i in range(start_days_ago, end_days_ago)
    )
    return total / (end_days_ago - start_days_ago)


# Garmin's ACWR is 7-day load over the 28-day average of weekly loads. The fallback must
# use the same windows, because everything downstream (_ACWR_BAND, load_status, the guide's
# 0.8-1.3 / >1.5 bands) is calibrated to that definition.
ACUTE_DAYS = 7
CHRONIC_DAYS = 28


def self_computed_load(conn: sqlite3.Connection, date_str: str) -> tuple[float | None, float | None]:
    """
    Source-agnostic ATL/CTL fallback, derived from our own `activities` table (Banister
    TRIMP) instead of Garmin's proprietary training-status endpoint. Used when Garmin
    has no recent load at all, or for Fitbit-only setups, so the ACWR readiness
    component doesn't just vanish (see readiness_from_db).

    Returns (None, None) with under 28 days of activity history.
    Returns (acute, chronic) as mean daily TRIMP over the trailing 7 and 28 days
    (coupled, like Garmin's). Only the *ratio* is meaningful, and only against the same
    windows: an earlier version used a TrainingPeaks-style EWMA (tau 7 vs tau 42 over 180
    days, acute week excluded), which is a *fitness* measure that deliberately remembers
    the whole marathon build. Against a post-race taper it read ATL/CTL 0.76 (form +24%)
    on a day Garmin said 1.7 — see tests/test_readiness.py::test_self_estimate_*.
    """
    as_of = date.fromisoformat(date_str)
    window_start = (as_of - timedelta(days=CHRONIC_DAYS - 1)).isoformat()

    hr_row = conn.execute(
        """SELECT resting_hr, max_hr FROM daily_metrics
           WHERE date <= ? AND resting_hr IS NOT NULL ORDER BY date DESC LIMIT 1""",
        (date_str,),
    ).fetchone()
    if not hr_row:
        return None, None
    resting_hr = hr_row[0]
    max_hr = hr_ceiling(conn, date_str)

    # A 28-day mean over fewer than 28 days of history counts the missing days as rest,
    # which inflates acute:chronic (10 even days -> ratio ~2.8). No estimate beats a bad one.
    first = conn.execute(
        "SELECT MIN(date) FROM activities WHERE date <= ? AND avg_hr IS NOT NULL AND duration_s IS NOT NULL",
        (date_str,),
    ).fetchone()
    if not first or not first[0] or (as_of - date.fromisoformat(first[0])).days < CHRONIC_DAYS - 1:
        return None, None

    daily_trimp = _daily_trimp(conn, window_start, date_str, resting_hr, max_hr)
    if not daily_trimp:
        return None, None

    atl = _rolling_mean_load(daily_trimp, as_of, 0, ACUTE_DAYS)
    ctl = _rolling_mean_load(daily_trimp, as_of, 0, CHRONIC_DAYS)
    return atl, ctl


GARMIN_LOAD_MAX_AGE_DAYS = 3


def garmin_load_asof(conn: sqlite3.Connection, date_str: str,
                     max_age_days: int = GARMIN_LOAD_MAX_AGE_DAYS) -> tuple[float | None, float | None, str | None]:
    """Garmin's (atl, ctl, as_of_date): the newest day <= date_str with *both* values,
    within max_age_days. Garmin publishes a day's training status after the morning sync,
    so first thing in the day today's row is often missing; yesterday's real value is a far
    better ACWR than a self-estimate (it was 1.38 vs the estimate's 0.76 on 2026-11-29).
    Never mixes dates between ATL and CTL."""
    row = conn.execute(
        """SELECT date,
                  MAX(CASE WHEN metric='atl' THEN value END),
                  MAX(CASE WHEN metric='ctl' THEN value END)
           FROM raw_daily_metrics
           WHERE source='garmin' AND metric IN ('atl','ctl') AND date <= ? AND date >= date(?, ?)
           GROUP BY date
           HAVING MAX(CASE WHEN metric='atl' THEN value END) IS NOT NULL
              AND MAX(CASE WHEN metric='ctl' THEN value END) IS NOT NULL
           ORDER BY date DESC LIMIT 1""",
        (date_str, date_str, f"-{max_age_days} days"),
    ).fetchone()
    if not row:
        return None, None, None
    return row[1], row[2], row[0]


GARMIN_STALE_DAYS = 2


def garmin_data_age_days(conn: sqlite3.Connection, date_str: str,
                         today: date | None = None) -> int | None:
    """Days since the newest Garmin-sourced daily metric on or before date_str, or None when
    there is none at all (Fitbit/Google-only setups have nothing to go stale). Measured from
    min(date_str, today): planning for a future date must not make current data look stale."""
    row = conn.execute(
        "SELECT MAX(date) FROM raw_daily_metrics WHERE source='garmin' AND date <= ?", (date_str,)
    ).fetchone()
    if not row or not row[0]:
        return None
    ref = min(date.fromisoformat(date_str), today or date.today())
    return max(0, (ref - date.fromisoformat(row[0])).days)


LOAD_DIVERGENCE_THRESHOLD = 0.3


def load_divergence_from_db(conn: sqlite3.Connection, date_str: str,
                            threshold: float = LOAD_DIVERGENCE_THRESHOLD) -> dict | None:
    """When Garmin's load exists for date_str, compare its ACWR to our self-estimate.
    Returns None when either is unavailable, else {garmin_ratio, self_ratio, diff, flagged}.
    flagged = |diff| > threshold, i.e. the two are not measuring the same thing."""
    g_atl, g_ctl, as_of = garmin_load_asof(conn, date_str, max_age_days=0)
    if as_of is None or not g_ctl:
        return None
    s_atl, s_ctl = self_computed_load(conn, date_str)
    if s_atl is None or not s_ctl:
        return None
    g_ratio, s_ratio = g_atl / g_ctl, s_atl / s_ctl
    diff = s_ratio - g_ratio
    return {
        "garmin_ratio": round(g_ratio, 2),
        "self_ratio": round(s_ratio, 2),
        "diff": round(diff, 2),
        "flagged": abs(diff) > threshold,
    }


# ── monotony / strain, decoupling trend, intensity distribution ──────────────
#
# Three coaching-facing signals ATL/CTL/TSB don't capture on their own: whether
# load variety across the week is itself a risk (monotony/strain), whether the
# aerobic base is trending better or worse across recent runs (decoupling
# trend), and whether recent training has actually been polarized or has
# drifted into the "grey zone" (intensity distribution). All computed at read
# time from data already collected, matching the illness_risk_from_db /
# sleep_regularity_from_db shape this module already assembles for
# get_workout_context — leveled dicts, not bare floats, so the MCP caller
# doesn't have to invent its own thresholds.

def training_monotony_strain(conn: sqlite3.Connection, date_str: str, window_days: int = 7) -> dict:
    """
    Foster's training monotony/strain: monotony = mean(daily load) / population
    SD(daily load) across a trailing week; strain = sum(daily load) * monotony.
    High monotony (>2.0) means load is spread evenly across days with little
    easy/hard contrast, which is itself an overtraining risk independent of
    how much total load there is. Rest days count as zero load (not skipped)
    — monotony is precisely a statement about variation across the week, so
    dropping rest days would hide the exact pattern it exists to catch (same
    reasoning as the rest-days-count-as-zero comment on _ewma_load above).

    Reference: Foster, C. (1998). "Monitoring training in athletes with
    reference to overtraining syndrome." Med Sci Sports Exerc, 30(7), 1164-8.
    """
    as_of = date.fromisoformat(date_str)
    window_start = (as_of - timedelta(days=window_days - 1)).isoformat()

    hr_row = conn.execute(
        """SELECT resting_hr, max_hr FROM daily_metrics
           WHERE date <= ? AND resting_hr IS NOT NULL ORDER BY date DESC LIMIT 1""",
        (date_str,),
    ).fetchone()
    if not hr_row:
        return {"monotony": None, "strain": None, "band": None, "detail": "insufficient HR data"}
    resting_hr, max_hr = hr_row[0], hr_ceiling(conn, date_str)

    daily_trimp = _daily_trimp(conn, window_start, date_str, resting_hr, max_hr)
    loads = [daily_trimp.get((as_of - timedelta(days=d)).isoformat(), 0.0) for d in range(window_days)]

    mean_load = sum(loads) / window_days
    if mean_load == 0:
        return {"monotony": None, "strain": None, "band": None, "detail": "no training in window"}

    variance = sum((l - mean_load) ** 2 for l in loads) / window_days
    sd = variance ** 0.5
    if sd == 0:
        return {
            "monotony": None, "strain": None, "band": "elevated",
            "detail": "identical daily load all week — no easy/hard contrast",
        }

    monotony = round(mean_load / sd, 2)
    strain = round(sum(loads) * monotony, 1)
    band = "elevated" if monotony > 2.0 else "normal"
    return {"monotony": monotony, "strain": strain, "band": band, "detail": None}


def decoupling_trend_from_db(conn: sqlite3.Connection, date_str: str, window_runs: int = 8) -> dict:
    """
    Trend in aerobic decoupling (HR:pace drift within a run, see
    _compute_decoupling in the Garmin importer) across the most recent
    qualifying runs on/before date_str. Falling decoupling means the aerobic
    base is improving and can absorb more intensity; rising decoupling means
    back off — a signal independent of same-day HRV/sleep.
    """
    rows = conn.execute(
        """SELECT date, decoupling_pct FROM activities
           WHERE date <= ? AND decoupling_pct IS NOT NULL
           ORDER BY date DESC LIMIT ?""",
        (date_str, window_runs),
    ).fetchall()
    if len(rows) < 4:
        return {"recent_avg_pct": None, "prior_avg_pct": None, "direction": None,
                "detail": "fewer than 4 qualifying runs"}

    values = [r[1] for r in rows]  # most recent first
    mid = len(values) // 2
    recent_avg = sum(values[:mid]) / mid
    prior_avg = sum(values[mid:]) / len(values[mid:])
    delta = recent_avg - prior_avg

    if abs(delta) < 1.0:  # within 1 percentage point — noise floor
        direction = "stable"
    elif delta < 0:
        direction = "improving"
    else:
        direction = "worsening"

    return {
        "recent_avg_pct": round(recent_avg, 2),
        "prior_avg_pct": round(prior_avg, 2),
        "direction": direction,
        "detail": None,
    }


# Three-zone intensity model (Seiler & Kjerland 2006; Stöggl & Sperlich 2014):
# zone 1 below the first ventilatory/lactate threshold, zone 2 between thresholds,
# zone 3 above the second. Polarization research is framed in these zones, not in a
# watch's 5-zone %HRmax bands: for a runner with LTHR 162 and Garmin zone 4 at
# 143-161, marathon-pace running sits in Garmin's "zone 4" yet below LT2. LT2 is taken
# as Garmin's lactate-threshold HR; LT1 isn't measured by the watch, so it's
# approximated at 89% of LTHR (the conventional top of an LTHR-based endurance zone)
# unless the user has set a measured one (training goal 'lt1_hr': lab test, talk test,
# DFA-alpha1) — the split is very sensitive to it, since much easy/steady running sits
# just either side of LT1.
# Time is apportioned from Garmin's per-zone seconds assuming HR is spread evenly
# within each Garmin zone. Falls back to Garmin zones 1-2 / 3 / 4-5 without an LTHR
# or zone boundaries.
LT1_FRACTION_OF_LTHR = 0.89


def _latest_lthr(conn: sqlite3.Connection, date_str: str, todays_lthr: float | None = None) -> float | None:
    """Latest lactate-threshold HR on/before date_str. todays_lthr overrides the lookup
    when the caller is mid-rebuild and today's row isn't committed yet."""
    if todays_lthr and todays_lthr > 0:
        return float(todays_lthr)
    row = conn.execute(
        "SELECT lactate_threshold_hr FROM daily_metrics WHERE date <= ? AND lactate_threshold_hr > 0 "
        "ORDER BY date DESC LIMIT 1", (date_str,)).fetchone()
    return float(row[0]) if row else None


def _lt1_setting(conn: sqlite3.Connection) -> float | None:
    row = conn.execute("SELECT value FROM training_goals WHERE metric='lt1_hr' AND value > 0").fetchone()
    return float(row[0]) if row else None


def latest_zone_floors(conn: sqlite3.Connection, date_str: str | None = None,
                       lookback_days: int | None = None) -> dict[int, float]:
    """Garmin's zone lower bounds (bpm per zone), newest activity first. The bounds are
    an account setting, so they can change (new LTHR / max HR) and a mix of old and new
    would be a zone set that never existed on the watch. So:

    1. Prefer a complete snapshot — the most recent single activity that recorded all
       five bounds. Current imports store every zone, including zero-second ones.
    2. Only if no activity has all five (older rows stored before zero-second zones were
       kept) fall back to the latest bound per zone across activities. That can mix
       configurations, so callers that need a trustworthy set should require all five
       zones and monotonic bounds (normalize.resolve_hr_zones does).

    date_str / lookback_days bound the activities considered; without them every
    activity counts (the intensity split only needs *a* best guess for old activities)."""
    sql = ("SELECT z.activity_id, z.zone, z.low_bpm FROM activity_hr_zones z "
           "LEFT JOIN activities a ON a.garmin_activity_id = z.activity_id "
           "WHERE z.low_bpm IS NOT NULL")
    params: list = []
    if date_str:
        sql += " AND a.date <= ?"
        params.append(date_str)
        if lookback_days:
            sql += " AND a.date > date(?, ?)"
            params += [date_str, f"-{lookback_days} days"]
    sql += " ORDER BY a.date DESC, a.start_time DESC, z.rowid DESC LIMIT 600"

    snapshots: dict[str, dict[int, float]] = {}
    merged: dict[int, float] = {}
    for activity_id, zone, low in conn.execute(sql, params):
        zone, low = int(zone), float(low)
        snapshots.setdefault(activity_id, {}).setdefault(zone, low)
        merged.setdefault(zone, low)
    for snap in snapshots.values():
        if sorted(snap) == [1, 2, 3, 4, 5]:
            return snap
    return merged


def _latest_zone_bounds(conn: sqlite3.Connection) -> dict[int, float]:
    """Best-guess Garmin bounds for activities stored before boundaries were kept."""
    return latest_zone_floors(conn)


def three_zone_seconds(zone_rows: list[tuple[int, float, float | None]], lthr: float | None,
                       fallback_bounds: dict[int, float],
                       lt1: float | None = None) -> tuple[float, float, float, str]:
    """(easy, moderate, hard) seconds and the model used, from one activity's (or a
    pooled set of) Garmin (zone, seconds, low_bpm) rows. lt1 overrides the
    LT1_FRACTION_OF_LTHR estimate when the user has a measured value."""
    # The activity's own bounds win; the latest known bounds fill any zones it lacks.
    bounds = {**fallback_bounds, **{z: lo for z, _, lo in zone_rows if lo is not None}}
    if not lthr or len(bounds) < len({z for z, _, _ in zone_rows}):
        easy = sum(s for z, s, _ in zone_rows if z <= 2)
        moderate = sum(s for z, s, _ in zone_rows if z == 3)
        hard = sum(s for z, s, _ in zone_rows if z >= 4)
        return easy, moderate, hard, "garmin_5zone"

    lt2 = lthr
    lt1 = lt1 if lt1 and lt1 < lt2 else LT1_FRACTION_OF_LTHR * lthr
    zones = sorted(bounds)
    easy = moderate = hard = 0.0
    for z, secs, _ in zone_rows:
        if not secs:
            continue
        lo = bounds[z]
        nxt = [bounds[k] for k in zones if k > z]
        prev = [bounds[k] for k in zones if k < z]
        hi = nxt[0] if nxt else lo + (lo - prev[-1] if prev else 15.0)  # top zone: same width
        width = max(1e-6, hi - lo)
        f_easy = max(0.0, min(hi, lt1) - lo) / width
        f_hard = max(0.0, hi - max(lo, lt2)) / width
        f_mod = max(0.0, 1.0 - f_easy - f_hard)
        easy += secs * f_easy
        moderate += secs * f_mod
        hard += secs * f_hard
    return easy, moderate, hard, "lthr_3zone"


# Hard work is classified by session, not heart rate. In intervals HR lags each rep by
# 1-2 min and drops in the recoveries, so HR time above LTHR badly undercounts it (here:
# six VO2max/anaerobic sessions in 12 weeks showed < 7 min above LTHR in total). Seiler &
# Kjerland 2006 found the same: HR time-in-zone shows a few % hard where session-goal
# classification of the same training shows ~15%. So for a session Garmin labels as
# hard (its training-effect label), all time above LT1 counts as hard; warm-up,
# cool-down and recoveries below LT1 stay easy. Easy vs moderate stays HR-based, which
# HR tracks well (steady efforts drifting across LT1).
HARD_SESSION_LABELS = ("VO2MAX", "ANAEROBIC", "SPRINT")
MODERATE_SESSION_LABELS = ("TEMPO", "THRESHOLD", "LACTATE")


def session_kind(label: str | None) -> str:
    """'hard' / 'moderate' / 'easy' from Garmin's trainingEffectLabel (e.g. VO2MAX,
    ANAEROBIC_CAPACITY, TEMPO, LACTATE_THRESHOLD, AEROBIC_BASE, RECOVERY)."""
    label = (label or "").upper()
    if any(k in label for k in HARD_SESSION_LABELS):
        return "hard"
    if any(k in label for k in MODERATE_SESSION_LABELS):
        return "moderate"
    return "easy"


def split_sessions(sessions: list[tuple[str | None, list[tuple[int, float, float | None]]]],
                   lthr: float | None, fallback_bounds: dict[int, float],
                   lt1: float | None = None) -> dict:
    """Hybrid intensity split over sessions [(training_effect_label, zone_rows), ...]:
    HR three-zone time per session (three_zone_seconds), with above-LT1 time in hard
    sessions reclassified as hard (see HARD_SESSION_LABELS). Also counts sessions by kind."""
    easy = moderate = hard = 0.0
    model = None
    counts = {"easy": 0, "moderate": 0, "hard": 0}
    models: dict[str, int] = {}
    for label, zone_rows in sessions:
        e, m, h, model = three_zone_seconds(zone_rows, lthr, fallback_bounds, lt1)
        models[model] = models.get(model, 0) + 1
        kind = session_kind(label)
        counts[kind] += 1
        if kind == "hard":
            m, h = 0.0, m + h
        easy, moderate, hard = easy + e, moderate + m, hard + h
    # Mixed windows (some activities without zone bounds and no fallback) report the
    # fallback model, so a partly-unanchored split isn't presented as fully LTHR-based.
    if len(models) > 1:
        model = "mixed"
    return {"easy": easy, "moderate": moderate, "hard": hard, "model": model,
            "models": models, "sessions": counts}


def intensity_distribution_from_db(conn: sqlite3.Connection, date_str: str, window_days: int = 14) -> dict:
    """
    Polarization over trailing running time: easy (below LT1), moderate (LT1 to LTHR),
    hard — see three_zone_seconds for the HR split and split_sessions for why hard is
    classified by session. From Garmin's real per-activity time-in-zone
    (activity_hr_zones) rather than whole-session avg HR. grey_zone_flag fires when
    moderate time dominates, the pattern polarized-training research associates with a
    plateau. 14-day window: a single week swings with one long run or one workout.
    """
    rows = conn.execute(
        """SELECT a.garmin_activity_id, json_extract(g.raw_json, '$.trainingEffectLabel'),
                  z.zone, z.seconds, z.low_bpm
           FROM activities a
           JOIN activity_hr_zones z ON z.activity_id = a.garmin_activity_id
           LEFT JOIN garmin_activities g ON g.activity_id = a.garmin_activity_id
           WHERE a.date <= ? AND a.date > date(?, ?)""",
        (date_str, date_str, f"-{window_days} days"),
    ).fetchall()
    by_activity: dict[str, tuple[str | None, list]] = {}
    for activity_id, label, z, secs, lo in rows:
        by_activity.setdefault(activity_id, (label, []))[1].append((int(z), secs or 0.0, lo))
    lthr, lt1 = _latest_lthr(conn, date_str), _lt1_setting(conn)
    split = split_sessions(list(by_activity.values()), lthr, _latest_zone_bounds(conn), lt1)
    easy, moderate, hard, model = split["easy"], split["moderate"], split["hard"], split["model"]
    total = easy + moderate + hard
    if total <= 0:
        return {"easy_pct": None, "moderate_pct": None, "hard_pct": None, "grey_zone_flag": None,
                "model": None, "detail": "no zone data in window"}

    lt1_used = None
    if model in ("lthr_3zone", "mixed") and lthr:
        lt1_used = lt1 if lt1 and lt1 < lthr else round(LT1_FRACTION_OF_LTHR * lthr)
    return {
        "easy_pct": round(easy / total * 100, 1),
        "moderate_pct": round(moderate / total * 100, 1),
        "hard_pct": round(hard / total * 100, 1),
        "grey_zone_flag": (moderate / total) > 0.30,
        "sessions": split["sessions"],
        "model": model,
        "activities_by_model": split["models"],
        "lt1_hr": lt1_used,
        "lt1_source": None if lt1_used is None else ("setting" if lt1 and lt1 < lthr else "estimated"),
        "detail": None,
    }


# Garmin's own 4-week "training load focus": load (EPOC-based, Firstbeat) split into
# low aerobic / high aerobic / anaerobic, with Garmin's target range for each and a
# verdict phrase. Complements the time split above rather than replacing it: being
# load-based and interval-aware, it registers hard work that HR time misses, but its
# "high aerobic" bucket mixes threshold/marathon-pace running with VO2max work, so it
# can't answer the easy-vs-moderate (grey zone) question. Read from the stored raw
# payload because the verdict is text, which raw_daily_metrics can't hold.
_LOAD_FOCUS_KEYS = (("low_aerobic", "monthlyLoadAerobicLow"),
                    ("high_aerobic", "monthlyLoadAerobicHigh"),
                    ("anaerobic", "monthlyLoadAnaerobic"))


def garmin_load_focus_from_db(conn: sqlite3.Connection, date_str: str) -> dict | None:
    from app.importers.garmin import load_balance_entry

    row = conn.execute(
        "SELECT date, payload_json FROM raw_import_payloads "
        "WHERE source='garmin' AND endpoint='get_training_status' AND date <= ? AND date > date(?, '-7 days') "
        "ORDER BY date DESC, id DESC LIMIT 1", (date_str, date_str)).fetchone()
    if not row:
        return None
    try:
        entry = load_balance_entry(json.loads(row[1]))
    except (ValueError, TypeError):
        return None
    if not entry:
        return None
    loads = {name: entry.get(key) for name, key in _LOAD_FOCUS_KEYS}
    if not any(isinstance(v, (int, float)) for v in loads.values()):
        return None
    total = sum(v for v in loads.values() if isinstance(v, (int, float)))
    targets = {
        name: {"min": entry.get(f"{key}TargetMin"), "max": entry.get(f"{key}TargetMax")}
        for name, key in _LOAD_FOCUS_KEYS
        if entry.get(f"{key}TargetMin") is not None or entry.get(f"{key}TargetMax") is not None
    }
    return {
        "as_of": row[0],
        "load": {k: round(v) for k, v in loads.items() if isinstance(v, (int, float))},
        "share_pct": {k: round(v / total * 100) for k, v in loads.items()
                      if isinstance(v, (int, float)) and total > 0},
        "targets": targets or None,
        "feedback": entry.get("trainingBalanceFeedbackPhrase"),
    }


# Exponential multipliers approximating Banister TRIMP's HRR-exponential shape,
# applied to real per-zone time (activity_hr_zones) instead of Garmin's proprietary
# training-effect score — self-computed so it doesn't depend on Garmin's algorithm.
_ZONE_LOAD_WEIGHTS = {1: 1.0, 2: 1.5, 3: 2.5, 4: 4.0, 5: 6.0}


def zone_weighted_training_load_rows(conn: sqlite3.Connection, since_clause: str) -> list[dict]:
    """
    Per-activity aerobic (zones 1-3) vs anaerobic (zones 4-5) load, in points,
    using real per-zone time so an interval session's recovery jogs don't get
    averaged into a misleadingly moderate score. Substitutes for Garmin's
    training-effect chart with a number we compute ourselves; not on Garmin's
    0-5 scale, so treat it as relative (session-to-session, week-to-week)
    rather than an absolute target.
    """
    rows = conn.execute(
        """SELECT a.garmin_activity_id, a.date, z.zone, z.seconds
           FROM activities a
           JOIN activity_hr_zones z ON z.activity_id = a.garmin_activity_id
           WHERE a.date >= date('now', ?)""",
        (since_clause,),
    ).fetchall()

    by_activity: dict[str, dict] = {}
    for activity_id, date_str, zone, seconds in rows:
        if not seconds:
            continue
        entry = by_activity.setdefault(activity_id, {"date": date_str, "aerobic": 0.0, "anaerobic": 0.0})
        points = (seconds / 60.0) * _ZONE_LOAD_WEIGHTS.get(int(zone), 0.0)
        if int(zone) <= 3:
            entry["aerobic"] += points
        else:
            entry["anaerobic"] += points

    return [
        {"date": v["date"], "aerobic_load": round(v["aerobic"], 1), "anaerobic_load": round(v["anaerobic"], 1)}
        for v in sorted(by_activity.values(), key=lambda v: v["date"])
    ]


# Every baseline-relative component scores NEUTRAL_SCORE when you're exactly at your
# own normal, so an ordinary day composes to ~65-70 ("Ready") and "Primed"/"Low" are
# reserved for days genuinely above/below normal. Calibrated on a year of real data:
# median ~68, Primed ~2% of days, Low/Rest ~13% — the latter concentrated in a
# stretch of HRV ~2 SD below normal with training dropped off, i.e. real dips.
NEUTRAL_SCORE = 65.0


def _interp(x: float, points: list[tuple[float, float]]) -> float:
    """Piecewise-linear lookup, flat beyond the end points."""
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


# z = SDs of the 7-day lnRMSSD mean from the 60-day normal. Normal range (-0.5 to +1
# SD) scores ~60-85; below it falls off steeply (a sustained drop is the fatigue
# signal); far above it eases back rather than rising (possible overreaching,
# Le Meur 2013) — never below 60 there, since high HRV alone isn't evidence of fatigue.
_HRV_BAND = [(-3.0, 5.0), (-0.5, 60.0), (0.0, NEUTRAL_SCORE + 1), (1.0, 85.0), (3.5, 60.0)]

# Acute:chronic ratio. Peaks when slightly fresh (0.85-0.95: form +5-15%, room for a
# hard day), neutral when building in the sweet spot, penalized more steeply on the
# high side (Gabbett 2016) than the low (detraining) side.
_ACWR_BAND = [(0.5, 15.0), (0.8, 75.0), (0.9, 88.0), (1.0, 75.0), (1.3, 58.0), (1.5, 15.0)]


def _hrv_band_score(z: float) -> float:
    """Score for the 7-day lnRMSSD rolling mean vs the 60-day normal (see _HRV_BAND)."""
    return _interp(z, _HRV_BAND)


# Weight of the ACWR component when it rests on our own estimate rather than Garmin's load.
SELF_LOAD_WEIGHT = 0.10
# Garmin load older than yesterday is still real but may predate a hard session or rest block.
STALE_GARMIN_LOAD_WEIGHT = 0.15


def compute_readiness(
    hrv: float | None,
    hrv_7d: float | None,
    hrv_cv: float | None,
    sleep_debt_score: float | None,
    rhr: float | None,
    rhr_7d: float | None,
    atl: float | None,
    ctl: float | None,
    load_source: str | None = None,
    hrv_z: float | None = None,
    rhr_sd: float | None = None,
    load_as_of: str | None = None,
    load_date: str | None = None,
) -> dict:
    """
    Compute a composite readiness score 0-100.

    hrv_z: 7-day rolling lnRMSSD vs 60-day normal, in SDs (preferred HRV input;
        hrv/hrv_7d ratio is the fallback when it's None).
    rhr_sd: SD of daily resting HR over the trailing 28 days (scores RHR in SDs;
        ratio fallback when None).

    Returns:
        score: int 0-100, or None if no data at all
        label: "Primed" / "Ready" / "Moderate" / "Low" / "Rest"
        color: CSS hex color
        components: list of dicts {name, score, weight, detail}
    """
    components: list[dict] = []

    # HRV (weight 0.35): 7-day rolling lnRMSSD vs 60-day normal range (Plews 2013),
    # with a penalty for elevated night-to-night variability (Plews 2013 / Buchheit 2014).
    hrv_score = detail = None
    if hrv_z is not None:
        hrv_score = _hrv_band_score(hrv_z)
        detail = f"7-day avg {hrv_z:+.1f} SD vs your 60-day normal"
        if hrv is not None:
            detail = f"{hrv:.0f}ms; " + detail
    elif hrv is not None and hrv_7d and hrv_7d > 0:
        ratio = hrv / hrv_7d
        # Neutral at baseline, +/- 2.5 points per percent deviation; capped 0-100
        hrv_score = min(100.0, max(0.0, NEUTRAL_SCORE + (ratio - 1.0) * 250.0))
        sign = "+" if ratio >= 1 else ""
        detail = f"{hrv:.0f}ms vs {hrv_7d:.0f}ms avg ({sign}{(ratio-1)*100:.0f}%)"
    if hrv_score is not None:
        if hrv_cv is not None:
            # Healthy trailing-week CV is roughly <=8%; penalize above that,
            # ramping to a 30pt cap by ~15% (capped so CV alone can't zero the score).
            cv_penalty = min(30.0, max(0.0, (hrv_cv - 0.08) / (0.15 - 0.08) * 30.0))
            hrv_score = max(0.0, hrv_score - cv_penalty)
            detail += f", CV {hrv_cv*100:.0f}%"
        components.append({"name": "HRV", "score": hrv_score, "weight": 0.35, "detail": detail})

    # Sleep debt: EWMA over trailing nights (weight 0.25)
    if sleep_debt_score is not None:
        components.append({
            "name": "Sleep",
            "score": float(sleep_debt_score),
            "weight": 0.25,
            "detail": f"Debt-adjusted {sleep_debt_score:.0f}/100",
        })

    # RHR vs 7-day rolling mean, inverted (weight 0.15)
    if rhr is not None and rhr_7d and rhr_7d > 0:
        if rhr_sd and rhr_sd > 0:
            # In SDs of normal day-to-day noise: neutral at baseline, -18 per SD elevated
            z = (rhr - rhr_7d) / rhr_sd
            rhr_score = min(100.0, max(0.0, NEUTRAL_SCORE - z * 18.0))
            rhr_detail = f"{rhr:.0f}bpm vs {rhr_7d:.0f}bpm avg ({z:+.1f} SD)"
        else:
            ratio = rhr / rhr_7d
            rhr_score = min(100.0, max(0.0, NEUTRAL_SCORE - (ratio - 1.0) * 500.0))
            rhr_detail = f"{rhr:.0f}bpm vs {rhr_7d:.0f}bpm avg"
        components.append({
            "name": "Resting HR",
            "score": rhr_score,
            "weight": 0.15,
            "detail": rhr_detail,
        })

    # Self-estimated load is a different, noisier quantity than Garmin's (backtest vs
    # Garmin's daily ratio: mean abs error ~0.2), so it counts for less and is labelled.
    if load_source == "self":
        load_suffix = " — Garmin load unavailable, using estimate (self-estimated)"
        load_weight = SELF_LOAD_WEIGHT
    elif load_source == "garmin_prev":
        load_suffix = f" (Garmin, as of {load_as_of or 'earlier'}; today's not synced yet)"
        load_weight = 0.25
        if load_as_of and load_date is not None:
            try:
                if (date.fromisoformat(load_date) - date.fromisoformat(load_as_of)).days > 1:
                    load_weight = STALE_GARMIN_LOAD_WEIGHT
            except ValueError:
                pass
    else:
        load_suffix, load_weight = "", 0.25

    # Training load (weight 0.25): acute:chronic ratio (see _ACWR_BAND). Form % =
    # (CTL-ATL)/CTL = 1-ACWR is the same information, so it's reported here rather
    # than scored separately.
    if atl is not None and ctl is not None and ctl > 0:
        acwr = atl / ctl
        acwr_score = _interp(acwr, _ACWR_BAND)
        form_pct = (1.0 - acwr) * 100
        components.append({
            "name": "ACWR",
            "score": acwr_score,
            "weight": load_weight,
            "detail": f"ATL/CTL {acwr:.2f}, form {form_pct:+.0f}%{load_suffix}",
        })

    if not components:
        return {"score": None, "label": "No data", "color": "#888", "components": [],
                "load_source": None, "load": None}

    total_weight = sum(c["weight"] for c in components)
    weighted_score = sum(c["score"] * c["weight"] for c in components) / total_weight
    score = round(weighted_score)

    if score >= 80:
        label, color = "Primed", "#2ecc71"
    elif score >= 65:
        label, color = "Ready", "#3498db"
    elif score >= 50:
        label, color = "Moderate", "#f39c12"
    elif score >= 35:
        label, color = "Low", "#e67e22"
    else:
        label, color = "Rest", "#e74c3c"

    load = None
    if atl is not None and ctl is not None and ctl > 0:
        load = {"source": load_source, "as_of": load_as_of, "acute": round(atl, 1),
                "chronic": round(ctl, 1), "ratio": round(atl / ctl, 4),
                "form_pct": round((ctl - atl) / ctl * 100, 1)}
    return {"score": score, "label": label, "color": color, "components": components,
            "load_source": load_source, "load": load}


def _source_flag(source_flags_json: str | None, metric: str) -> str | None:
    if not source_flags_json:
        return None
    try:
        flag = json.loads(source_flags_json).get(metric)
    except (ValueError, TypeError):
        return None
    return flag if isinstance(flag, str) else None


def _is_computed_rhr_flag(source_flags_json: str | None) -> bool:
    """True if that day's resting_hr came from _resting_hr_from_intraday (flagged
    "<source>_intraday" in normalize.py) rather than a vendor's own RHR figure."""
    flag = _source_flag(source_flags_json, "resting_hr")
    return flag is not None and flag.endswith("_intraday")


def _hrv_method(source_flags_json: str | None) -> str:
    """Which HRV methodology produced a day's value. Baselines only compare like with
    like: Garmin's overnight HRV, Google Health's all-day rollup, and the overnight
    recompute from Google Health intraday samples ("google_health_intraday") are three
    different scales. The intraday recompute is overnight-only like Garmin's but can read
    roughly a third lower on the same nights, so mixing it into a Garmin baseline turns
    a source switch into a fake HRV crash. Rows with no flag are assumed Garmin (first in
    DEFAULT_SOURCE_PRIORITY). That only holds if no pre-flag row came from another source:
    scripts/backtest.py reports unflagged HRV days so it can be checked on real data."""
    return _source_flag(source_flags_json, "hrv") or "garmin"


def readiness_from_db(conn: sqlite3.Connection, date_str: str | None = None) -> dict:
    """Query today's metrics and compute readiness. date_str defaults to today."""
    if date_str is None:
        date_str = date.today().isoformat()

    row = conn.execute(
        "SELECT hrv, sleep_score, resting_hr, source_flags_json FROM daily_metrics WHERE date=?",
        (date_str,),
    ).fetchone()

    hrv = sleep_score = rhr = None
    today_rhr_computed = False
    today_hrv_method = "garmin"
    if row:
        hrv, sleep_score, rhr, today_flags = row
        today_rhr_computed = _is_computed_rhr_flag(today_flags)
        today_hrv_method = _hrv_method(today_flags)

    trailing = conn.execute(
        """SELECT hrv, resting_hr, source_flags_json FROM daily_metrics
           WHERE date >= date(?, '-7 days') AND date < ?""",
        (date_str, date_str),
    ).fetchall()
    # Both baselines must be like-for-like: mixing methodologies (vendor RHR vs our
    # intraday-computed RHR; Google's all-day HRV rollup vs overnight-only HRV)
    # through the readiness ratios' large multipliers produces a false floor/ceiling
    # on methodology-transition days, not real signal.
    hrv_values_7d = [
        r[0] for r in trailing
        if r[0] is not None and _hrv_method(r[2]) == today_hrv_method
    ]
    rhr_values_7d = [
        r[1] for r in trailing
        if r[1] is not None and _is_computed_rhr_flag(r[2]) == today_rhr_computed
    ]
    hrv_7d = sum(hrv_values_7d) / len(hrv_values_7d) if hrv_values_7d else None
    rhr_7d = sum(rhr_values_7d) / len(rhr_values_7d) if rhr_values_7d else None
    hrv_cv = _ln_rmssd_cv(hrv_values_7d + ([hrv] if hrv is not None else []))
    hrv_z = _hrv_rolling_z(conn, date_str, today_hrv_method)
    rhr_sd = _rhr_sd(conn, date_str, today_rhr_computed)

    sleep_rows = conn.execute(
        """SELECT date, sleep_score FROM daily_metrics
           WHERE date <= ? AND date > date(?, '-10 days') AND sleep_score IS NOT NULL""",
        (date_str, date_str),
    ).fetchall()
    sleep_debt = _sleep_debt_score(sleep_rows) if sleep_rows else sleep_score

    # Prefer Garmin's own load: today's if synced, else the newest of the last few days
    # (flagged as such). Only with none of that, fall back to our own estimate. Never mix
    # Garmin ATL with self-computed CTL (or vice versa) — same like-for-like reasoning as
    # the HRV/RHR baseline methodology matching above.
    atl, ctl, load_as_of = garmin_load_asof(conn, date_str)
    load_source = None
    if load_as_of is not None:
        load_source = "garmin" if load_as_of == date_str else "garmin_prev"
    else:
        atl, ctl = self_computed_load(conn, date_str)
        if atl is not None and ctl is not None:
            load_source = "self"

    return compute_readiness(hrv, hrv_7d, hrv_cv, sleep_debt, rhr, rhr_7d, atl, ctl, load_source,
                             hrv_z=hrv_z, rhr_sd=rhr_sd, load_as_of=load_as_of, load_date=date_str)


HRV_BASELINE_DAYS = 60
HRV_BASELINE_MIN_NIGHTS = 21
RHR_SD_DAYS = 28
RHR_SD_MIN_DAYS = 10


def _hrv_rolling_z(conn: sqlite3.Connection, date_str: str, method: str) -> float | None:
    """7-day rolling mean of ln(RMSSD) ending date_str, in SDs from the mean of the
    HRV_BASELINE_DAYS nights before it (Plews 2013). Methodology-matched like the 7-day
    baseline. None until there are >= 4 recent and HRV_BASELINE_MIN_NIGHTS baseline nights."""
    rows = conn.execute(
        """SELECT date, hrv, source_flags_json FROM daily_metrics
           WHERE date <= ? AND date > date(?, ?) AND hrv > 0""",
        (date_str, date_str, f"-{HRV_BASELINE_DAYS + 7} days"),
    ).fetchall()
    week_start = (date.fromisoformat(date_str) - timedelta(days=6)).isoformat()
    recent, baseline = [], []
    for d, v, flags in rows:
        if _hrv_method(flags) != method:
            continue
        (recent if d >= week_start else baseline).append(math.log(v))
    if len(recent) < 4 or len(baseline) < HRV_BASELINE_MIN_NIGHTS:
        return None
    sd = statistics.pstdev(baseline)
    if sd <= 0:
        return None
    return (sum(recent) / len(recent) - statistics.fmean(baseline)) / sd


def _rhr_sd(conn: sqlite3.Connection, date_str: str, computed: bool) -> float | None:
    """SD of daily resting HR over the RHR_SD_DAYS before date_str, methodology-matched."""
    rows = conn.execute(
        """SELECT resting_hr, source_flags_json FROM daily_metrics
           WHERE date < ? AND date >= date(?, ?) AND resting_hr IS NOT NULL""",
        (date_str, date_str, f"-{RHR_SD_DAYS} days"),
    ).fetchall()
    values = [v for v, flags in rows if _is_computed_rhr_flag(flags) == computed]
    if len(values) < RHR_SD_MIN_DAYS:
        return None
    sd = statistics.pstdev(values)
    return sd if sd > 0 else None


# ── illness / physiological-stress risk ──────────────────────────────────────
#
# Heuristic, not a validated diagnostic score — no consumer vendor (Garmin,
# Oura, WHOOP) has published peer-reviewed validation of their composite
# illness-risk weighting, and neither has this. What the literature does
# support:
#
#   - Multi-signal beats any single signal. A systematic review of wearable-
#     based SARS-CoV-2 detection found resting HR, HRV, and respiratory rate
#     each carry independent signal, while skin temperature alone was the
#     least reliable metric in isolation — it adds value only in combination.
#     Overnight respiratory rate in particular is very stable night to night,
#     so a rise of ~1 breath/min is unusual (Miller et al. 2020; Natarajan
#     et al. 2020).
#     Reference: Kamišalić, A. et al. (2022). "The role of wearable devices
#     in detecting SARS-CoV-2: A systematic review." IJERPH / PMC9020803.
#     Reference: Miller, D.J. et al. (2020). "Analyzing changes in respiratory
#     rate to predict the risk of COVID-19 infection." PLoS ONE, 15(12).
#     Reference: Natarajan, A. et al. (2020). "Assessment of physiological
#     signs associated with COVID-19 measured using wearable devices."
#     npj Digit Med, 3, 156.
#
#   - Baselines: the better-performing detectors compare against several weeks
#     of the person's own data that *excludes* the days being tested (e.g. a
#     28-day baseline, Mishra et al. 2020, Nat Biomed Eng 4:1208). A short
#     baseline that includes the deviating days partly absorbs the very
#     change it's meant to catch.
#
#   - The signals don't always move together — they can cascade over a few
#     days rather than all shifting on the same day (RHR first, skin temp
#     next, HRV later, symptoms after). That pattern is well-documented in
#     consumer wearable illness-detection write-ups but not itself peer-
#     reviewed, so a slower cascade across the trailing window still
#     surfaces (in `signals`/`detail`) rather than being discarded. But it
#     caps at "yellow" rather than "red": in practice, requiring only *some*
#     2+ signals anywhere in a 3-day window (rather than concordant on the
#     same night) turned out to over-alert in the field — three fairly
#     independent metrics each have their own day-to-day noise, so "2+
#     somewhere in 3 days" is hit by chance far more often than "2+ on the
#     same night" is, without being meaningfully better evidence of an
#     actual physiological event. Same-night concordance is the harder,
#     more specific bar reserved for "red".
#
# Each signal is evaluated against the athlete's own trailing baseline (same
# 7-day HRV/RHR baselines as compute_readiness, methodology-matched via the
# source_flags_json checks) rather than an absolute threshold, since normal
# ranges vary hugely between people.

def compute_illness_risk(
    days: list[dict],
) -> dict:
    """
    days: list of {date, rhr, rhr_baseline, rhr_sd, hrv, hrv_baseline, hrv_log_sd,
    skin_temp_deviation, resp, resp_baseline, resp_sd}, most recent last (the resp_*
    keys are optional). `rhr_sd`/`hrv_log_sd` are the trailing-
    baseline-window standard deviations (constant across days, like the baselines
    themselves) and are optional — missing/zero falls back to a fixed threshold.

    Returns {level: "green"|"yellow"|"red"|None, label, color, detail, signals}
    where signals is a list of the individual triggers found in the window.

    Triggers are relative to each person's own trailing variability, not a flat
    cutoff, because a flat bpm/ratio threshold reads as "possible illness" for
    someone whose day-to-day RHR/HRV noise is simply larger than that cutoff —
    that's the over-alerting failure mode this guards against. A day only
    triggers when it's an unusual outlier *for this person* (>= Z_THRESHOLD
    trailing SDs from their own baseline), falling back to the flat threshold
    only when there isn't enough baseline variability data to estimate an SD
    (as opposed to a genuinely stable baseline, where a real SD of ~0 makes the
    z-score comparison correctly stricter, not undefined).

    Red requires same-day concordance: 2+ signals crossing threshold on the
    exact same night, not merely somewhere within the trailing window. An
    earlier version treated any 2+ signals found anywhere in the window as
    red, including a slow cascade (RHR up day 1, skin temp up day 2, HRV down
    day 3, none concordant on a single day) — that reads as a strong claim
    ("possible stress/illness") from evidence that's actually just multiple
    separate, weaker single-signal observations. Same-day concordance is
    harder to produce by chance across three fairly independent metrics, so
    it's a meaningfully stronger claim than a cascade and is the only thing
    that should carry the "red" label. A non-concordant cascade still counts
    toward `signals`/`detail` (context worth surfacing) but caps at yellow.

    If the concordant day's signals aren't still active as of the most recent
    day — everything has since reverted — the level is capped at yellow with
    a distinct "resolved" label instead of red, so a same-day double-trigger
    on a past day doesn't read as an active state days after it passed. A
    past-only trigger still surfaces in `detail`/`signals` either way.
    """
    Z_THRESHOLD = 1.5        # trailing SDs from personal baseline to count as a trigger
    RHR_DELTA_BPM = 3.0       # fallback: bpm above baseline, used only if rhr_sd is unavailable
    HRV_RATIO = 0.90          # fallback: fraction of baseline, used only if hrv_log_sd is unavailable
    SKIN_TEMP_C = 0.3         # degrees C above personal baseline (already baseline-relative upstream)
    RESP_DELTA = 1.0          # fallback: breaths/min above baseline, used only if resp_sd is unavailable

    triggers: dict[str, dict] = {}  # signal name -> first/strongest trigger found
    most_recent_date = days[-1].get("date") if days else None
    active_today: set[str] = set()  # signal names currently crossed on most_recent_date
    day_signals: dict[str, set[str]] = {}  # date -> signal names triggered that day

    def _recency(d: str | None) -> str:
        if not d or not most_recent_date:
            return d or ""
        try:
            n = (date.fromisoformat(most_recent_date) - date.fromisoformat(d)).days
        except ValueError:
            return d
        if n <= 0:
            return "today"
        if n == 1:
            return "yesterday"
        return f"{n} days ago"

    for day in days:
        d = day.get("date")
        is_today = d == most_recent_date

        rhr, rhr_base = day.get("rhr"), day.get("rhr_baseline")
        rhr_sd = day.get("rhr_sd")
        if rhr is not None and rhr_base:
            delta = rhr - rhr_base
            threshold = Z_THRESHOLD * rhr_sd if rhr_sd else RHR_DELTA_BPM
            if delta >= threshold:
                if "Resting HR" not in triggers:
                    triggers["Resting HR"] = {"date": d, "detail": f"Resting HR +{delta:.0f}bpm vs baseline ({_recency(d)})"}
                day_signals.setdefault(d, set()).add("Resting HR")
                if is_today:
                    active_today.add("Resting HR")

        hrv, hrv_base = day.get("hrv"), day.get("hrv_baseline")
        hrv_log_sd = day.get("hrv_log_sd")
        if hrv is not None and hrv_base:
            ratio = hrv / hrv_base
            threshold_ratio = math.exp(-Z_THRESHOLD * hrv_log_sd) if hrv_log_sd else HRV_RATIO
            if ratio <= threshold_ratio:
                if "HRV" not in triggers:
                    triggers["HRV"] = {"date": d, "detail": f"HRV {ratio*100:.0f}% of baseline ({_recency(d)})"}
                day_signals.setdefault(d, set()).add("HRV")
                if is_today:
                    active_today.add("HRV")

        resp, resp_base = day.get("resp"), day.get("resp_baseline")
        resp_sd = day.get("resp_sd")
        if resp is not None and resp_base:
            delta = resp - resp_base
            # Floor the SD-based threshold: overnight resp rate can be so stable that
            # 1.5 SD is a fraction of a breath, below the sensor's own resolution.
            threshold = max(0.5, Z_THRESHOLD * resp_sd) if resp_sd else RESP_DELTA
            if delta >= threshold:
                if "Respiratory rate" not in triggers:
                    triggers["Respiratory rate"] = {
                        "date": d, "detail": f"Overnight breathing +{delta:.1f}/min vs baseline ({_recency(d)})"}
                day_signals.setdefault(d, set()).add("Respiratory rate")
                if is_today:
                    active_today.add("Respiratory rate")

        skin_temp = day.get("skin_temp_deviation")
        if skin_temp is not None and skin_temp >= SKIN_TEMP_C:
            if "Skin temp" not in triggers:
                triggers["Skin temp"] = {"date": d, "detail": f"Skin temp +{skin_temp:.1f}°C vs baseline ({_recency(d)})"}
            day_signals.setdefault(d, set()).add("Skin temp")
            if is_today:
                active_today.add("Skin temp")

    signals = [t["detail"] for t in triggers.values()]
    n = len(triggers)
    n_today = len(active_today)

    have_any_data = any(
        day.get("rhr_baseline") or day.get("hrv_baseline") or day.get("resp_baseline")
        or day.get("skin_temp_deviation") is not None
        for day in days
    )
    if not have_any_data:
        return {"level": None, "label": "No data", "color": "#888", "detail": "", "signals": []}

    concordant_days = [d for d, sigs in day_signals.items() if len(sigs) >= 2]
    # A concordant day only counts as still "active" if its own signals (not
    # some other unrelated signal that happens to be active today) are still
    # crossed as of the most recent day — otherwise a same-night double
    # trigger from days ago would read as red forever just because something
    # else, unrelated, is mildly elevated today.
    concordant_still_active = any(
        d == most_recent_date or (day_signals[d] & active_today)
        for d in concordant_days
    )

    if concordant_still_active:
        level, label, color = "red", "Elevated recovery signal", "#e74c3c"
    elif n >= 1 and n_today == 0:
        # Everything that crossed threshold in the window has since reverted —
        # don't read as an active state days after it passed.
        level, label, color = "yellow", "Recent deviation (resolved)", "#f39c12"
    elif n >= 1:
        level, label, color = "yellow", "Mild deviation", "#f39c12"
    else:
        level, label, color = "green", "Normal range", "#2ecc71"

    detail = "; ".join(signals) if signals else "RHR, HRV, breathing rate, and skin temp all within normal range."
    return {"level": level, "label": label, "color": color, "detail": detail, "signals": signals}


ILLNESS_BASELINE_DAYS = 28


def illness_risk_from_db(conn: sqlite3.Connection, date_str: str | None = None, window_days: int = 3) -> dict:
    """Trailing-window illness/stress risk (see compute_illness_risk). The baseline is
    the ILLNESS_BASELINE_DAYS days *before* the window, so the days being tested don't
    dilute their own baseline; it represents "normal for you", not a rolling comparison
    point, so it stays fixed across the window."""
    if date_str is None:
        date_str = date.today().isoformat()

    window_rows = conn.execute(
        """SELECT date, resting_hr, hrv, skin_temp_deviation, source_flags_json, sleep_breathing_rate
           FROM daily_metrics
           WHERE date <= ? AND date > date(?, ?)
           ORDER BY date""",
        (date_str, date_str, f"-{window_days} days"),
    ).fetchall()
    if not window_rows:
        return {"level": None, "label": "No data", "color": "#888", "detail": "", "signals": []}

    today_flags = window_rows[-1][4]
    today_rhr_computed = _is_computed_rhr_flag(today_flags)
    today_hrv_method = _hrv_method(today_flags)

    window_start = (date.fromisoformat(date_str) - timedelta(days=window_days - 1)).isoformat()
    baseline_rows = conn.execute(
        """SELECT hrv, resting_hr, source_flags_json, sleep_breathing_rate FROM daily_metrics
           WHERE date >= date(?, ?) AND date < ?""",
        (window_start, f"-{ILLNESS_BASELINE_DAYS} days", window_start),
    ).fetchall()
    hrv_values = [
        r[0] for r in baseline_rows
        if r[0] is not None and _hrv_method(r[2]) == today_hrv_method
    ]
    rhr_values = [
        r[1] for r in baseline_rows
        if r[1] is not None and _is_computed_rhr_flag(r[2]) == today_rhr_computed
    ]
    resp_values = [r[3] for r in baseline_rows if r[3] is not None]
    hrv_baseline = sum(hrv_values) / len(hrv_values) if hrv_values else None
    rhr_baseline = sum(rhr_values) / len(rhr_values) if rhr_values else None
    resp_baseline = sum(resp_values) / len(resp_values) if resp_values else None

    # Baseline-window SDs, used to scale triggers to this person's own noise
    # (see compute_illness_risk). Need >=4 samples for either to be meaningful,
    # same floor as _ln_rmssd_cv.
    rhr_sd = statistics.pstdev(rhr_values) if len(rhr_values) >= 4 else None
    resp_sd = statistics.pstdev(resp_values) if len(resp_values) >= 4 else None
    hrv_log_sd = _ln_rmssd_cv(hrv_values)

    days = [
        {
            "date": r[0],
            "rhr": r[1],
            "rhr_baseline": rhr_baseline,
            "rhr_sd": rhr_sd,
            # A window day measured by a different HRV method than the baseline
            # can't be compared to it (see _hrv_method) — leave it out.
            "hrv": r[2] if _hrv_method(r[4]) == today_hrv_method else None,
            "hrv_baseline": hrv_baseline,
            "hrv_log_sd": hrv_log_sd,
            "skin_temp_deviation": r[3],
            "resp": r[5],
            "resp_baseline": resp_baseline,
            "resp_sd": resp_sd,
        }
        for r in window_rows
    ]
    return compute_illness_risk(days)


# ── sleep regularity ─────────────────────────────────────────────────────────
#
# Night-to-night consistency of bed/wake times, independent of duration or
# score — increasingly shown to predict recovery on its own (Windred, D.P. et
# al. (2024). "Sleep regularity is a stronger predictor of mortality risk than
# sleep duration." Sleep, 47(1)). Reported separately rather than folded into
# the weighted readiness score above, since it's a slower-moving trend
# (multi-week pattern) rather than an acute daily input.
#
# Bed/wake hours wrap at midnight, so plain min/max SD would overstate
# variability for anyone who crosses it — circular standard deviation
# (Mardia, K.V. (1972). "Statistics of Directional Data") handles that
# correctly by treating each time-of-day as an angle around a 24h clock.

def _circular_sd_hours(hours: list[float]) -> float | None:
    if len(hours) < 3:
        return None
    angles = [h / 24 * 2 * math.pi for h in hours]
    n = len(angles)
    sin_sum = sum(math.sin(a) for a in angles)
    cos_sum = sum(math.cos(a) for a in angles)
    r = min(1.0, math.sqrt(sin_sum ** 2 + cos_sum ** 2) / n)
    if r <= 0:
        return 12.0  # maximally irregular
    circular_sd_rad = math.sqrt(-2 * math.log(r))
    return circular_sd_rad / (2 * math.pi) * 24


def sleep_regularity_index(intervals: dict[str, tuple[float, float]]) -> float | None:
    """
    Sleep Regularity Index (Phillips et al. 2017, Sci Rep 7:3216; the metric used by
    Windred et al. 2024): the probability of being in the same state (asleep/awake)
    at any two time points 24h apart, rescaled to -100..100 (100 = identical timing
    every day). Computed from main sleep episodes only — nights are
    {date: (start_epoch_s, end_epoch_s)} — so wake bouts inside a night and naps
    aren't counted. For each pair of consecutive nights, the minutes where the two
    disagree are the symmetric difference of night 1 shifted +24h and night 2.
    Needs >= 5 consecutive-night pairs.
    """
    pair_scores = []
    for d, (s1, e1) in intervals.items():
        nxt = (date.fromisoformat(d) + timedelta(days=1)).isoformat()
        if nxt not in intervals:
            continue
        s2, e2 = intervals[nxt]
        s1, e1 = s1 + 86400, e1 + 86400
        overlap = max(0.0, min(e1, e2) - max(s1, s2))
        mismatch_min = ((e1 - s1) + (e2 - s2) - 2 * overlap) / 60
        pair_scores.append(max(-100.0, 100.0 - 200.0 * mismatch_min / 1440))
    if len(pair_scores) < 5:
        return None
    return sum(pair_scores) / len(pair_scores)


def sleep_regularity(nights: list[tuple[float, float]],
                     intervals: dict[str, tuple[float, float]] | None = None) -> dict:
    """
    Args:
        nights: list of (wake_hour, time_in_bed_min) tuples, most recent 14 or so
                nights. time_in_bed includes awake minutes, so wake - time_in_bed is
                the actual bedtime (sleep duration alone excludes them and puts
                bedtime late).
        intervals: {date: (start_epoch_s, end_epoch_s)} sleep episodes, when the
                source provides them — enables the Sleep Regularity Index.

    Returns:
        score: 0-100 (100 = perfectly consistent timing), or None if too few nights.
               The SRI (clamped at 0) when there are enough consecutive nights,
               otherwise derived from the circular SD of bed/wake times.
        method: "sri" or "circular_sd"
        sri: the raw Sleep Regularity Index, or None
        wake_sd_hours, bedtime_sd_hours: circular SD of each, in hours
    """
    wake_hours = [w for w, _ in nights if w is not None]
    bedtimes = [
        (w - d / 60) % 24
        for w, d in nights
        if w is not None and d is not None
    ]

    wake_sd = _circular_sd_hours(wake_hours)
    bedtime_sd = _circular_sd_hours(bedtimes)
    sri = sleep_regularity_index(intervals) if intervals else None
    if wake_sd is None and bedtime_sd is None and sri is None:
        return {"score": None, "method": None, "sri": None,
                "wake_sd_hours": None, "bedtime_sd_hours": None}

    if sri is not None:
        score, method = round(max(0.0, sri)), "sri"
    else:
        sds = [sd for sd in (wake_sd, bedtime_sd) if sd is not None]
        avg_sd = sum(sds) / len(sds)
        # SD of 0h -> 100; SD of 2.5h -> 0 (a "goes to bed within ~15min most
        # nights" athlete scores high, someone routinely off by 2h+ scores low)
        score, method = round(max(0.0, min(100.0, 100.0 - avg_sd * 40.0))), "circular_sd"

    return {
        "score": score,
        "method": method,
        "sri": round(sri, 1) if sri is not None else None,
        "wake_sd_hours": round(wake_sd, 2) if wake_sd is not None else None,
        "bedtime_sd_hours": round(bedtime_sd, 2) if bedtime_sd is not None else None,
    }


def _wake_hours_from_db(conn: sqlite3.Connection, date_str: str, window_days: int) -> dict[str, float]:
    """sleep_wake_hour only lives in raw_daily_metrics (not the daily_metrics wide
    table), so resolve it per-date with the usual garmin-first source priority."""
    return {d: n["wake_hour"] for d, n in _nights_from_db(conn, date_str, window_days).items()}


def _nights_from_db(conn: sqlite3.Connection, date_str: str, window_days: int) -> dict[str, dict]:
    """
    Per-night sleep timing for the window ending date_str, garmin-first per date:
    {date: {wake_hour, time_in_bed_min, interval}}. interval is (start, end) epoch
    seconds when the source stored them (sleep_start_epoch/sleep_end_epoch), and then
    time in bed is exact. Otherwise it's estimated: Garmin's sleep duration excludes
    awake minutes, so they're added back; Google Health's duration is the session
    length, which already includes them.
    """
    rows = conn.execute(
        """SELECT date, source, metric, value FROM raw_daily_metrics
           WHERE metric IN ('sleep_wake_hour', 'sleep_start_epoch', 'sleep_end_epoch',
                            'sleep_duration_min', 'sleep_awake_min')
             AND source IN ('garmin', 'google_health')
             AND date <= ? AND date > date(?, ?)""",
        (date_str, date_str, f"-{window_days} days"),
    ).fetchall()
    by_key: dict[tuple[str, str], dict[str, float]] = {}
    for d, source, metric, value in rows:
        by_key.setdefault((d, source), {})[metric] = value

    nights: dict[str, dict] = {}
    for d in sorted({d for d, _ in by_key}):
        for source in ("garmin", "google_health"):
            m = by_key.get((d, source))
            if not m or m.get("sleep_wake_hour") is None:
                continue
            interval = None
            if m.get("sleep_start_epoch") and m.get("sleep_end_epoch")                     and m["sleep_end_epoch"] > m["sleep_start_epoch"]:
                interval = (m["sleep_start_epoch"], m["sleep_end_epoch"])
                in_bed = (interval[1] - interval[0]) / 60
            elif m.get("sleep_duration_min"):
                in_bed = m["sleep_duration_min"] + (
                    (m.get("sleep_awake_min") or 0.0) if source == "garmin" else 0.0)
            else:
                in_bed = None
            nights[d] = {"wake_hour": m["sleep_wake_hour"], "time_in_bed_min": in_bed,
                         "interval": interval}
            break
    return nights


def _circular_mean_hours(hours: list[float]) -> float | None:
    if not hours:
        return None
    angles = [h / 24 * 2 * math.pi for h in hours]
    sin_sum = sum(math.sin(a) for a in angles)
    cos_sum = sum(math.cos(a) for a in angles)
    if sin_sum == 0 and cos_sum == 0:
        return None
    return (math.atan2(sin_sum, cos_sum) / (2 * math.pi) * 24) % 24


def average_wake_hour_from_db(conn: sqlite3.Connection, date_str: str | None = None, window_days: int = 7) -> float | None:
    """
    Trailing circular-mean wake hour, for anchoring bedtime recommendations on a
    typical wake time rather than a single (possibly anomalous — early alarm, travel,
    bad night) day's actual wake. Falls back to None if no recent data, letting the
    caller fall back to today's actual wake_hour.
    """
    if date_str is None:
        date_str = date.today().isoformat()
    wake_by_date = _wake_hours_from_db(conn, date_str, window_days)
    return _circular_mean_hours([h for h in wake_by_date.values() if h is not None])


def sleep_regularity_from_db(conn: sqlite3.Connection, date_str: str | None = None, window_days: int = 14) -> dict:
    if date_str is None:
        date_str = date.today().isoformat()
    nights = _nights_from_db(conn, date_str, window_days)
    return sleep_regularity(
        [(n["wake_hour"], n["time_in_bed_min"]) for n in nights.values()],
        {d: n["interval"] for d, n in nights.items() if n["interval"]},
    )


# ── chronotype ───────────────────────────────────────────────────────────────
#
# The alertness curve's circadian peak defaults to 15:00, a population-typical
# chronotype. People differ by several hours, and the standard field measure of
# chronotype is mid-sleep on free days, MSF (Roenneberg, T. et al. (2003). "Life
# between clocks: daily temporal patterns of human chronotypes." J Biol Rhythms,
# 18(1), 80-90). The circadian phase of alertness tracks it, so the peak is placed
# a fixed offset after MSF — 11h, which maps the population-typical MSF of ~04:00
# onto the default 15:00. Free days are approximated as weekend mornings (nights of
# Fri/Sat), since there's no calendar; falls back to all nights when there are too
# few weekends. No correction for oversleep on free days (MSFsc), so heavy
# weekend catch-up sleep shifts the estimate slightly late.
CIRCADIAN_PEAK_DEFAULT = 15.0
MSF_TO_PEAK_HOURS = 11.0


def circadian_peak_hour_from_db(conn: sqlite3.Connection, date_str: str | None = None,
                                window_days: int = 28) -> float:
    if date_str is None:
        date_str = date.today().isoformat()
    nights = _nights_from_db(conn, date_str, window_days)
    mid = {d: (n["wake_hour"] - n["time_in_bed_min"] / 120) % 24
           for d, n in nights.items() if n["time_in_bed_min"]}
    free = [h for d, h in mid.items() if date.fromisoformat(d).weekday() >= 5]
    sample = free if len(free) >= 4 else (list(mid.values()) if len(mid) >= 7 else [])
    msf = _circular_mean_hours(sample)
    if msf is None:
        return CIRCADIAN_PEAK_DEFAULT
    # Keep within a plausible range; an MSF far outside it is more likely shift
    # work or bad data than a chronotype.
    return max(12.0, min(19.0, (msf + MSF_TO_PEAK_HOURS) % 24))


def alertness_curve(
    wake_hour: float,
    sleep_score: float = 75.0,
    hours: int = 17,
    caffeine_doses: list[tuple[float, float]] | None = None,
    activity_boosts: list[tuple[float, float]] | None = None,
    strain_events: list[tuple[float, float]] | None = None,
    strain_tau_hours: float = 6.0,
    circadian_peak_hour: float = CIRCADIAN_PEAK_DEFAULT,
) -> list[dict]:
    """
    Simplified two-process alertness model (Borbély 1982; Daan, Beersma, Borbély 1984).

    Combines:
      - Circadian signal C(t): cosine peaking mid-afternoon (circadian_peak_hour,
        15:00 by default; see circadian_peak_hour_from_db for the chronotype shift)
      - Homeostatic pressure S(t): exponential rise over the waking day
      - Sleep-quality factor: low score shifts starting S upward
      - Caffeine boost: blocks adenosine, suppressing S with ~5h half-life
        (Nehlig et al. 1992; Lovallo et al. 2006)
      - Exercise boost: post-workout sympathetic arousal suppresses sleep pressure
        for ~2-3h after the session; effect scales with intensity (RPE or avg HR proxy)

    Args:
        wake_hour: local hour of waking (e.g. 6.5 = 6:30am)
        sleep_score: 0-100 sleep quality; sets residual sleep pressure at wake
        hours: how many hours forward to forecast
        caffeine_doses: list of (dose_mg, local_hour_of_dose) tuples for today
        activity_boosts: list of (intensity_0_to_1, local_end_hour) tuples for today
        strain_events: list of (TRIMP, hours_since_wake_when_activity_ended).
        strain_tau_hours: exponential decay time constant for exercise strain.

    Returns:
        List of {hour, alertness} dicts at 15-min resolution.
    """
    quality = 0.6 + 0.4 * max(0.0, min(sleep_score / 100.0, 1.0))
    s0 = 1.0 - quality  # residual sleep pressure at wake; worse sleep = higher S

    result = []
    for i in range(hours * 4):  # 15-min steps
        t = i / 4.0  # hours since waking
        hour = (wake_hour + t) % 24

        # Circadian component: cosine peaking at circadian_peak_hour (15:00 for a
        # typical chronotype, shifted by the user's own mid-sleep timing). Produces
        # the expected morning-rise → afternoon-peak → evening-decline pattern.
        C = (math.cos(2 * math.pi * (hour - circadian_peak_hour) / 24) + 1) / 2

        # Homeostatic pressure: rises from s0 toward 1 over the waking period
        S = s0 + (1 - s0) * (1 - math.exp(-t / 16.0))

        # Caffeine: each dose reduces effective S via adenosine-receptor blockade
        # Effect peaks ~45min post-dose, decays with 5h half-life
        caffeine_reduction = 0.0
        if caffeine_doses:
            for dose_mg, dose_local_hour in caffeine_doses:
                hours_since = (hour - dose_local_hour) % 24
                if 0 < hours_since <= 12:
                    ramp = min(1.0, hours_since / 0.75)  # 0 → peak over 45 min
                    decay = math.exp(-0.693 * max(0.0, hours_since - 0.75) / 5.0)
                    caffeine_reduction += (dose_mg / 200.0) * 0.25 * ramp * decay

        # Exercise: post-workout sympathetic arousal suppresses perceived sleep pressure.
        # Effect peaks immediately after session end, decays with 90-min half-life.
        # Intensity 1.0 (hard effort) reduces S by up to 0.20 at peak.
        exercise_reduction = 0.0
        if activity_boosts:
            for intensity, end_local_hour in activity_boosts:
                hrs_since = (hour - end_local_hour) % 24
                if 0 < hrs_since <= 4:
                    exercise_reduction += intensity * 0.20 * math.exp(-0.693 * hrs_since / 1.5)

        S_effective = max(0.0, S - caffeine_reduction - exercise_reduction)

        # A TRIMP of 100 gives a ~10 point initial penalty, capped at 18
        # points. This describes intraday availability, not multi-day recovery.
        strain_debt = 0.0
        if strain_events:
            for trimp, end_hours_since_wake in strain_events:
                hours_since_end = t - end_hours_since_wake
                if hours_since_end >= 0:
                    initial_penalty = min(0.18, max(0.0, trimp) / 1000.0)
                    strain_debt += initial_penalty * math.exp(-hours_since_end / max(0.1, strain_tau_hours))
        strain_debt = min(0.18, strain_debt)

        # Sleep quality enters once, through s0 (residual sleep pressure at wake).
        # It used to also scale the whole curve, counting poor sleep twice.
        raw = C * 0.65 + (1 - S_effective) * 0.35
        base_alertness = max(5.0, min(100.0, raw * 100))
        alertness = round(max(5.0, base_alertness - strain_debt * 100), 1)

        result.append({"hour": round(hour, 3), "alertness": alertness,
                       "exercise_strain": round(strain_debt * 100, 1)})

    return result


def trimp_from_hr_samples(
    hr_samples: list[float], duration_minutes: float, resting_hr: float,
    max_hr: float = 190.0, min_samples: int = 10,
) -> float | None:
    """Return an HR-reserve-weighted TRIMP estimate; reject sparse coverage."""
    values = [float(v) for v in hr_samples if v is not None and v > 0]
    if len(values) < min_samples or duration_minutes <= 0 or max_hr <= resting_hr:
        return None
    reserve = max_hr - resting_hr
    k = _trimp_k()
    weighted = []
    for bpm in values:
        hrr = min(1.0, max(0.0, (bpm - resting_hr) / reserve))
        weighted.append(hrr * math.exp(k * hrr))
    return round(duration_minutes * sum(weighted) / len(weighted), 2)


# ── cross-source consistency checks ──────────────────────────────────────────
#
# Mainspring's derived signals and Garmin's own analysis are computed independently.
# When they contradict each other, at least one is wrong, and a coach acting on either
# alone can drift for weeks — e.g. Mainspring flagging "too much grey zone" while
# Garmin flags a high-aerobic (threshold) shortage, with the coaching routine cutting
# intensity on the former. These checks surface the conflict
# in the same payload so it's seen the day it starts.

def _is_high_aerobic_shortage(feedback: str | None) -> bool:
    fb = (feedback or "").upper()
    return "SHORTAGE" in fb and "HIGH" in fb and "AEROBIC" in fb


def _is_hard_work_shortage(feedback: str | None) -> bool:
    """A shortage of threshold-or-harder load (high-aerobic or anaerobic) — not a
    low-aerobic one, which means too little *easy* volume and argues the opposite way."""
    fb = (feedback or "").upper()
    return "SHORTAGE" in fb and "LOW" not in fb and ("AEROBIC" in fb or "ANAEROBIC" in fb)


def consistency_checks(
    readiness: dict | None,
    garmin_training_readiness: float | None,
    intensity_distribution: dict | None,
    garmin_load_focus: dict | None,
    hr_zones_source: str | None,
    hrv_method_today: str | None = None,
    hrv_method_usual: str | None = None,
    load_divergence: dict | None = None,
    garmin_data_age_days: int | None = None,
) -> list[dict]:
    """Return [{check, status: 'conflict'|'warning', detail, guidance}] — only the
    checks that fired. An empty list means the sources agree (or there's nothing to
    compare)."""
    out: list[dict] = []
    near_race = bool(garmin_load_focus and garmin_load_focus.get("near_race"))
    feedback = (garmin_load_focus or {}).get("feedback")

    if intensity_distribution and intensity_distribution.get("grey_zone_flag") and \
            _is_high_aerobic_shortage(feedback) and not near_race:
        out.append({
            "check": "intensity_vs_garmin_load_focus",
            "status": "conflict",
            "detail": (f"Mainspring flags grey-zone drift (moderate "
                       f"{intensity_distribution.get('moderate_pct')}%) but Garmin reports "
                       f"{feedback}: too little threshold-type work."),
            "guidance": "Don't cut intensity on grey_zone_flag alone, and don't treat Garmin's "
                        "verdict as settled either. Look at the actual recent sessions and "
                        "intensity_distribution, use Garmin's load focus as extra evidence "
                        "(it is interval-aware), and check the LT1 setting behind the "
                        "grey-zone split.",
        })

    sessions = (intensity_distribution or {}).get("sessions") or {}
    if _is_hard_work_shortage(feedback) and not near_race and \
            (sessions.get("hard", 0) + sessions.get("moderate", 0)) == 0 and sessions:
        out.append({
            "check": "no_quality_sessions",
            "status": "warning",
            "detail": (f"No sessions classified moderate or hard in the last 14 days, and Garmin "
                       f"reports {feedback}."),
            "guidance": "A hint, not a verdict: session classification is approximate. If a "
                        "build is under way and there's no red flag, a quality session is "
                        "probably due.",
        })

    if readiness and readiness.get("score") is not None and garmin_training_readiness is not None:
        diff = readiness["score"] - garmin_training_readiness
        if abs(diff) >= 25:
            out.append({
                "check": "readiness_vs_garmin",
                "status": "conflict",
                "detail": (f"Mainspring readiness {readiness['score']} ({readiness.get('label')}) vs "
                           f"Garmin training readiness {garmin_training_readiness:.0f}."),
                "guidance": "Look at the raw HRV/RHR/sleep numbers rather than either score.",
            })

    if garmin_data_age_days is not None and garmin_data_age_days > GARMIN_STALE_DAYS:
        out.append({
            "check": "garmin_data_stale",
            "status": "warning",
            "detail": (f"No Garmin data has landed for {garmin_data_age_days} days. Garmin-sourced "
                       f"fields (training load, body battery, stress, VO2max, new activities) are "
                       f"stale. Fields whose `sources` entry is another provider (e.g. Google "
                       f"Health sleep/HRV) are not affected — but if Garmin is also your sleep/HRV "
                       f"source, those are stale too."),
            "guidance": "Say so in the recommendation. Null Garmin fields mean 'not synced', not "
                        "zero; recent sessions may be missing from the activity list, so ask the "
                        "athlete what they did. Tell them to check the importer (Garmin auth).",
        })

    if load_divergence and load_divergence.get("flagged"):
        out.append({
            "check": "load_ratio_vs_garmin",
            "status": "warning",
            "detail": (f"Self-estimated ACWR {load_divergence['self_ratio']:.2f} vs Garmin "
                       f"{load_divergence['garmin_ratio']:.2f} (differ by "
                       f"{abs(load_divergence['diff']):.2f}, threshold {LOAD_DIVERGENCE_THRESHOLD})."),
            "guidance": "Readiness is already using Garmin's load; this is an alarm on our own "
                        "estimate (avg-HR TRIMP understates hard/long sessions; or its inputs are "
                        "off: HR ceiling, missing activities). Don't act on it — just don't trust "
                        "a self-estimated ACWR on days Garmin's is missing.",
        })

    if hr_zones_source and hr_zones_source != "garmin":
        out.append({
            "check": "hr_zones_source",
            "status": "warning",
            "detail": (f"HR zones are estimated ({hr_zones_source}), not the watch's own zones."
                       + (" The %HRmax ceiling is a percentile of recent daily peaks and reads "
                          "low if there have been no recent hard efforts." if hr_zones_source == "hrmax" else "")),
            "guidance": "Quote zone targets loosely; they may not match the watch's alerts.",
        })

    if hrv_method_today and hrv_method_usual and hrv_method_today != hrv_method_usual:
        out.append({
            "check": "hrv_source_switch",
            "status": "warning",
            "detail": (f"Today's HRV comes from {hrv_method_today}, not the usual "
                       f"{hrv_method_usual}; the two read on different scales."),
            "guidance": "Don't read today's HRV against recent nights; lean on RHR and sleep.",
        })
    return out


def usual_hrv_method(conn: sqlite3.Connection, date_str: str, days: int = 28) -> str | None:
    """Most common HRV methodology over the trailing window (today excluded)."""
    counts: dict[str, int] = {}
    for (flags,) in conn.execute(
        "SELECT source_flags_json FROM daily_metrics WHERE date < ? AND date >= date(?, ?) AND hrv > 0",
        (date_str, date_str, f"-{days} days"),
    ):
        m = _hrv_method(flags)
        counts[m] = counts.get(m, 0) + 1
    return max(counts, key=counts.get) if counts else None
