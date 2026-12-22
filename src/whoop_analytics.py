"""
Deterministic personal health analytics over the local WHOOP SQLite cache.

Pure data-layer computation: zero network calls, zero MCP dependency.
LLMs are notoriously unreliable at arithmetic across 30+ JSON records;
this module computes baselines, circular bedtime timing, ACWR training
load, streaks, anomaly flags, correlations, and daily briefings
deterministically in Python.
"""

from __future__ import annotations

import math
import statistics
from datetime import UTC, datetime, timedelta
from datetime import date as date_cls
from typing import Any

from whoop_store import WhoopStore

__all__ = ["build_today_briefing", "compute_trends"]

MIN_CORRELATION_PAIRS = 10
MIN_TREND_DAYS = 7
MAX_TREND_DAYS = 365


def _parse_date(s: str) -> date_cls:
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"date must be YYYY-MM-DD: {s!r}") from exc


def _local_date(rec: dict[str, Any] | None) -> str | None:
    """Return the record's local calendar date YYYY-MM-DD, falling back to UTC."""
    if not rec:
        return None
    for key in ("start_local", "start_utc"):
        val = rec.get(key)
        if isinstance(val, str) and len(val) >= 10:
            return val[:10]
    return None


def _hhmm_minutes(local_iso: str | None) -> float | None:
    """Extract HH:MM minutes past midnight [0, 1440) from an ISO timestamp."""
    if not local_iso or "T" not in local_iso:
        return None
    try:
        dt = datetime.fromisoformat(local_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    return float(dt.hour * 60 + dt.minute + dt.second / 60.0)


def _shifted_bedtime_minutes(local_iso: str | None) -> float | None:
    """Map bedtime HH:MM onto a continuous nocturnal axis centered on midnight.

    Hours < 12 are shifted by +24h so ``23:30`` (1410) and ``00:30`` (1470)
    are 60 minutes apart instead of 23 hours apart.
    """
    mins = _hhmm_minutes(local_iso)
    if mins is None:
        return None
    return mins + 1440.0 if mins < 720.0 else mins


def _minutes_to_hhmm(minutes: float) -> str:
    wrapped = round(minutes) % 1440
    hh, mm = divmod(wrapped, 60)
    return f"{hh:02d}:{mm:02d}"


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _round_opt(value: float | None, ndigits: int = 2) -> float | None:
    if value is None:
        return None
    rounded = round(value, ndigits)
    return 0.0 if rounded == 0 else rounded


def _metric_stats(
    all_vals: list[float],
    recent_7d_vals: list[float],
    *,
    ndigits: int = 2,
) -> dict[str, Any] | None:
    if not all_vals:
        return None
    med = statistics.median(all_vals)
    mean = statistics.fmean(all_vals)
    std = statistics.pstdev(all_vals) if len(all_vals) >= 2 else None
    p10 = _percentile(all_vals, 10.0)
    p90 = _percentile(all_vals, 90.0)
    r7_med = statistics.median(recent_7d_vals) if recent_7d_vals else None
    delta = (r7_med - med) if r7_med is not None else None
    z7 = ((r7_med - med) / std) if (r7_med is not None and std and std > 0) else None
    return {
        "count": len(all_vals),
        "median": round(med, ndigits),
        "mean": round(mean, ndigits),
        "std": _round_opt(std, ndigits),
        "p10": _round_opt(p10, ndigits),
        "p90": _round_opt(p90, ndigits),
        "min": round(min(all_vals), ndigits),
        "max": round(max(all_vals), ndigits),
        "recent_7d_median": _round_opt(r7_med, ndigits),
        "delta_7d_vs_window": _round_opt(delta, ndigits),
        "z_score_7d": _round_opt(z7, 2),
    }


def _pearson_r(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 2:
        return None
    mx = statistics.fmean(xs)
    my = statistics.fmean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    den_x = sum((x - mx) ** 2 for x in xs)
    den_y = sum((y - my) ** 2 for y in ys)
    denom = math.sqrt(den_x * den_y)
    if denom == 0.0:
        return None
    return num / denom


def _readiness_zone(recovery_score: float | None) -> str | None:
    if recovery_score is None:
        return None
    if recovery_score >= 67.0:
        return "green"
    if recovery_score >= 34.0:
        return "yellow"
    return "red"


def _asleep_seconds(sleep: dict[str, Any]) -> float | None:
    parts = [
        sleep.get("deep_sleep_seconds"),
        sleep.get("rem_sleep_seconds"),
        sleep.get("light_sleep_seconds"),
    ]
    present = [float(p) for p in parts if p is not None]
    if not present:
        return None
    return sum(present)


def _sleep_debt_hours(sleep: dict[str, Any]) -> float | None:
    needed = sleep.get("sleep_needed_seconds")
    if not isinstance(needed, dict):
        return None
    debt_s = needed.get("need_from_sleep_debt_seconds")
    if debt_s is None:
        return None
    return float(debt_s) / 3600.0


def _correlation_summary(
    pairs: list[tuple[float, float]],
    *,
    pairing: str,
) -> dict[str, Any]:
    if len(pairs) < MIN_CORRELATION_PAIRS:
        return {
            "status": "insufficient_data",
            "pairs": len(pairs),
            "min_required": MIN_CORRELATION_PAIRS,
            "pairing": pairing,
        }
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    r = _pearson_r(xs, ys)

    ordered = sorted(pairs, key=lambda p: p[0])
    k = max(1, math.ceil(len(ordered) * 0.2))
    bottom_vals = [p[1] for p in ordered[:k]]
    top_vals = [p[1] for p in ordered[-k:]]
    bottom_mean = statistics.fmean(bottom_vals)
    top_mean = statistics.fmean(top_vals)
    return {
        "status": "ok",
        "pairs": len(pairs),
        "pearson_r": _round_opt(r, 3),
        "top_20pct_mean": round(top_mean, 2),
        "bottom_20pct_mean": round(bottom_mean, 2),
        "gap": round(top_mean - bottom_mean, 2),
        "pairing": pairing,
    }


def _select_primary_sleeps(sleeps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    for s in sleeps:
        if s.get("nap"):
            continue
        cid = s.get("cycle_id")
        key = f"cycle:{cid}" if cid is not None else f"id:{s.get('id')}"
        prev = by_key.get(key)
        if prev is None or (s.get("in_bed_seconds") or 0) > (prev.get("in_bed_seconds") or 0):
            by_key[key] = s
    return list(by_key.values())


def _is_scored(rec: dict[str, Any]) -> bool:
    return rec.get("score_state") == "SCORED"


def _consistency_label(bedtime_std_min: float | None) -> str | None:
    if bedtime_std_min is None:
        return None
    if bedtime_std_min <= 20.0:
        return "very_consistent"
    if bedtime_std_min <= 45.0:
        return "consistent"
    if bedtime_std_min <= 75.0:
        return "moderate"
    return "irregular"


def _acwr_status(acwr: float | None) -> str | None:
    if acwr is None:
        return None
    if acwr < 0.8:
        return "undertraining"
    if acwr <= 1.3:
        return "optimal"
    if acwr <= 1.5:
        return "caution"
    return "high_risk"


def _iso_bound(d: date_cls) -> str:
    return f"{d.isoformat()}T00:00:00.000Z"


def compute_trends(
    store: WhoopStore,
    *,
    days: int = 30,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Compute personal WHOOP baselines, timing, load, streaks, anomalies, and correlations.

    Reads solely from SQLite. Raises ``ValueError`` on invalid ``days`` or
    ``end_date`` so tool wrappers can map directly to ``VALIDATION_ERROR``.
    """
    if (
        not isinstance(days, int)
        or isinstance(days, bool)
        or not (MIN_TREND_DAYS <= days <= MAX_TREND_DAYS)
    ):
        raise ValueError(f"days must be an integer in [{MIN_TREND_DAYS}, {MAX_TREND_DAYS}]")

    end_d = _parse_date(end_date) if end_date else datetime.now(UTC).date()
    start_d = end_d - timedelta(days=days - 1)
    recent_7d_start = end_d - timedelta(days=6)
    chronic_start = end_d - timedelta(days=27)

    # Widen SQL window by 2 days on both ends so non-UTC local dates are included.
    query_start = _iso_bound(min(start_d, chronic_start) - timedelta(days=2))
    query_end = _iso_bound(end_d + timedelta(days=2))

    raw_cycles = store.query_range("cycles", start=query_start, end=query_end)
    raw_recoveries = store.query_range("recoveries", start=query_start, end=query_end)
    raw_sleeps = store.query_range("sleeps", start=query_start, end=query_end)
    raw_workouts = store.query_range("workouts", start=query_start, end=query_end)

    start_s = start_d.isoformat()
    end_s = end_d.isoformat()
    r7_s = recent_7d_start.isoformat()
    chronic_s = chronic_start.isoformat()

    # Map cycles by id so recoveries without start_local/start_utc inherit date.
    cycle_date_by_id: dict[str, str] = {}
    cycle_by_id_all: dict[str, dict[str, Any]] = {}
    for c in raw_cycles:
        cid = c.get("id")
        if cid is not None:
            cid_s = str(cid)
            cycle_by_id_all[cid_s] = c
            cdate = _local_date(c)
            if cdate:
                cycle_date_by_id[cid_s] = cdate

    def _rec_date(rec: dict[str, Any]) -> str | None:
        cid = rec.get("cycle_id")
        if cid is not None and str(cid) in cycle_date_by_id:
            return cycle_date_by_id[str(cid)]
        end_local = rec.get("end_local")
        if isinstance(end_local, str) and len(end_local) >= 10:
            return end_local[:10]
        return _local_date(rec)

    def _in_window(d: str | None, lo: str, hi: str) -> bool:
        return d is not None and lo <= d <= hi

    # Filter to requested window [start_d, end_d].
    win_cycles_all = [c for c in raw_cycles if _in_window(_local_date(c), start_s, end_s)]
    win_recs_all = [r for r in raw_recoveries if _in_window(_rec_date(r), start_s, end_s)]
    win_sleeps_all = [s for s in raw_sleeps if _in_window(_rec_date(s), start_s, end_s)]
    win_workouts_all = [w for w in raw_workouts if _in_window(_local_date(w), start_s, end_s)]

    cycles = [c for c in win_cycles_all if _is_scored(c)]
    recoveries = [r for r in win_recs_all if _is_scored(r)]
    sleeps = [s for s in win_sleeps_all if _is_scored(s)]
    workouts = [w for w in win_workouts_all if _is_scored(w)]

    excluded_unscored = {
        "cycles": len(win_cycles_all) - len(cycles),
        "recoveries": len(win_recs_all) - len(recoveries),
        "sleeps": len(win_sleeps_all) - len(sleeps),
        "workouts": len(win_workouts_all) - len(workouts),
    }

    primary_sleeps = _select_primary_sleeps(sleeps)
    naps = [s for s in sleeps if s.get("nap")]

    # ---------- Baselines ----------
    def _collect(
        records: list[dict[str, Any]],
        extractor: Any,
        date_fn: Any = _local_date,
        *,
        ndigits: int = 2,
    ) -> dict[str, Any] | None:
        all_v: list[float] = []
        r7_v: list[float] = []
        for rec in records:
            val = extractor(rec)
            if val is None:
                continue
            fval = float(val)
            all_v.append(fval)
            d = date_fn(rec)
            if d and r7_s <= d <= end_s:
                r7_v.append(fval)
        return _metric_stats(all_v, r7_v, ndigits=ndigits)

    def _stage_pct(sleep: dict[str, Any], field: str) -> float | None:
        in_bed = sleep.get("in_bed_seconds")
        val = sleep.get(field)
        if not in_bed or in_bed <= 0 or val is None:
            return None
        return (float(val) / float(in_bed)) * 100.0

    baselines: dict[str, Any] = {
        "recovery_score": _collect(
            recoveries, lambda r: r.get("recovery_score"), _rec_date, ndigits=1
        ),
        "hrv_rmssd_ms": _collect(recoveries, lambda r: r.get("hrv_rmssd_ms"), _rec_date, ndigits=1),
        "resting_heart_rate_bpm": _collect(
            recoveries, lambda r: r.get("resting_heart_rate_bpm"), _rec_date, ndigits=1
        ),
        "spo2_pct": _collect(recoveries, lambda r: r.get("spo2_pct"), _rec_date, ndigits=2),
        "skin_temp_c": _collect(recoveries, lambda r: r.get("skin_temp_c"), _rec_date, ndigits=2),
        "respiratory_rate": _collect(
            primary_sleeps, lambda s: s.get("respiratory_rate"), _rec_date, ndigits=2
        ),
        "sleep_hours": _collect(
            primary_sleeps,
            lambda s: (a / 3600.0) if (a := _asleep_seconds(s)) is not None else None,
            _rec_date,
            ndigits=2,
        ),
        "in_bed_hours": _collect(
            primary_sleeps,
            lambda s: (
                (float(s["in_bed_seconds"]) / 3600.0)
                if s.get("in_bed_seconds") is not None
                else None
            ),
            _rec_date,
            ndigits=2,
        ),
        "sleep_performance_pct": _collect(
            primary_sleeps, lambda s: s.get("sleep_performance_pct"), _rec_date, ndigits=1
        ),
        "sleep_efficiency_pct": _collect(
            primary_sleeps, lambda s: s.get("sleep_efficiency_pct"), _rec_date, ndigits=1
        ),
        "sleep_consistency_pct": _collect(
            primary_sleeps, lambda s: s.get("sleep_consistency_pct"), _rec_date, ndigits=1
        ),
        "deep_sleep_pct": _collect(
            primary_sleeps, lambda s: _stage_pct(s, "deep_sleep_seconds"), _rec_date, ndigits=1
        ),
        "rem_sleep_pct": _collect(
            primary_sleeps, lambda s: _stage_pct(s, "rem_sleep_seconds"), _rec_date, ndigits=1
        ),
        "sleep_debt_hours": _collect(primary_sleeps, _sleep_debt_hours, _rec_date, ndigits=2),
        "strain": _collect(cycles, lambda c: c.get("strain"), _local_date, ndigits=2),
        "calories": _collect(cycles, lambda c: c.get("calories"), _local_date, ndigits=0),
        "step_count": _collect(cycles, lambda c: c.get("step_count"), _local_date, ndigits=0),
    }

    # ---------- Sleep timing (midnight-safe circular bedtime stats) ----------
    bed_mins = [
        m
        for s in primary_sleeps
        if (m := _shifted_bedtime_minutes(s.get("start_local") or s.get("start_utc"))) is not None
    ]
    wake_mins = [
        m
        for s in primary_sleeps
        if (m := _hhmm_minutes(s.get("end_local") or s.get("end_utc"))) is not None
    ]
    bed_std = statistics.pstdev(bed_mins) if len(bed_mins) >= 2 else None
    wake_std = statistics.pstdev(wake_mins) if len(wake_mins) >= 2 else None
    sleep_timing: dict[str, Any] = {
        "sample_nights": max(len(bed_mins), len(wake_mins)),
        "median_bedtime_local": _minutes_to_hhmm(statistics.median(bed_mins)) if bed_mins else None,
        "median_waketime_local": _minutes_to_hhmm(statistics.median(wake_mins))
        if wake_mins
        else None,
        "bedtime_std_minutes": _round_opt(bed_std, 1),
        "waketime_std_minutes": _round_opt(wake_std, 1),
        "consistency_label": _consistency_label(bed_std),
    }

    # ---------- Training load (ACWR 7d / 28d + workouts + HR zones) ----------
    scored_chronic_cycles = [
        c for c in raw_cycles if _is_scored(c) and _in_window(_local_date(c), chronic_s, end_s)
    ]
    acute_strains = [
        float(c["strain"])
        for c in scored_chronic_cycles
        if c.get("strain") is not None and _in_window(_local_date(c), r7_s, end_s)
    ]
    chronic_strains = [
        float(c["strain"]) for c in scored_chronic_cycles if c.get("strain") is not None
    ]
    acute_avg = statistics.fmean(acute_strains) if acute_strains else None
    chronic_avg = statistics.fmean(chronic_strains) if chronic_strains else None
    acwr = (
        (acute_avg / chronic_avg)
        if (acute_avg is not None and chronic_avg and chronic_avg > 0)
        else None
    )

    zone_keys = ("zone_zero", "zone_one", "zone_two", "zone_three", "zone_four", "zone_five")
    zone_seconds: dict[str, float] = {k: 0.0 for k in zone_keys}
    sports: dict[str, int] = {}
    total_workout_seconds = 0.0
    for w in workouts:
        sname = w.get("sport_name") or f"sport_{w.get('sport_id', 'unknown')}"
        sports[sname] = sports.get(sname, 0) + 1
        ws = w.get("start_utc")
        we = w.get("end_utc")
        if ws and we:
            try:
                t0 = datetime.fromisoformat(ws.replace("Z", "+00:00"))
                t1 = datetime.fromisoformat(we.replace("Z", "+00:00"))
                if t1 > t0:
                    total_workout_seconds += (t1 - t0).total_seconds()
            except ValueError:
                pass
        zd = w.get("zone_durations_seconds")
        if isinstance(zd, dict):
            for k in zone_keys:
                val = zd.get(k)
                if val is not None:
                    zone_seconds[k] += float(val)

    total_zone_s = sum(zone_seconds.values())
    hr_zone_minutes = {k: round(v / 60.0, 1) for k, v in zone_seconds.items()}
    zone_two_pct = (
        round((zone_seconds["zone_two"] / total_zone_s) * 100.0, 1) if total_zone_s > 0 else None
    )
    hi_pct = (
        round(((zone_seconds["zone_four"] + zone_seconds["zone_five"]) / total_zone_s) * 100.0, 1)
        if total_zone_s > 0
        else None
    )

    training_load: dict[str, Any] = {
        "acute_7d_avg_strain": _round_opt(acute_avg, 2),
        "chronic_28d_avg_strain": _round_opt(chronic_avg, 2),
        "acwr_7d_28d": _round_opt(acwr, 2),
        "acwr_status": _acwr_status(acwr),
        "workout_count": len(workouts),
        "total_workout_minutes": round(total_workout_seconds / 60.0, 1),
        "sports": dict(sorted(sports.items(), key=lambda kv: (-kv[1], kv[0]))),
        "hr_zone_minutes": hr_zone_minutes,
        "zone_two_pct": zone_two_pct,
        "high_intensity_pct": hi_pct,
    }

    # ---------- Streaks ----------
    rec_by_cycle: dict[str, dict[str, Any]] = {}
    for r in recoveries:
        cid = r.get("cycle_id")
        if cid is not None:
            rec_by_cycle[str(cid)] = r

    sleep_by_cycle: dict[str, dict[str, Any]] = {}
    for s in primary_sleeps:
        cid = s.get("cycle_id")
        if cid is not None:
            sleep_by_cycle[str(cid)] = s

    zone_by_date: dict[str, str] = {}
    zone_counts = {"green": 0, "yellow": 0, "red": 0}
    for r in sorted(recoveries, key=lambda rec: _rec_date(rec) or ""):
        z = _readiness_zone(r.get("recovery_score"))
        d = _rec_date(r)
        if z is None or d is None:
            continue
        zone_by_date[d] = z
    for z in zone_by_date.values():
        zone_counts[z] += 1

    ordered_zone_dates = sorted(zone_by_date.keys())
    current_zone: str | None = None
    current_streak = 0
    if ordered_zone_dates:
        current_zone = zone_by_date[ordered_zone_dates[-1]]
        for d in reversed(ordered_zone_dates):
            if zone_by_date[d] == current_zone:
                current_streak += 1
            else:
                break

    longest_green = 0
    running_green = 0
    prev_d: date_cls | None = None
    for d_str in ordered_zone_dates:
        d_obj = _parse_date(d_str)
        if zone_by_date[d_str] == "green":
            if prev_d is not None and (d_obj - prev_d).days == 1:
                running_green += 1
            else:
                running_green = 1
            longest_green = max(longest_green, running_green)
        else:
            running_green = 0
        prev_d = d_obj

    streaks: dict[str, Any] = {
        "current_zone": current_zone,
        "current_streak_days": current_streak,
        "longest_green_streak_days": longest_green,
        "zone_counts": zone_counts,
    }

    # ---------- Anomalies ----------
    anomalies: list[dict[str, Any]] = []

    def _add_anomaly(
        *,
        date_str: str,
        metric: str,
        value: float,
        baseline: float,
        z_score: float | None,
        severity: str,
        context: str,
    ) -> None:
        anomalies.append(
            {
                "date": date_str,
                "metric": metric,
                "value": round(value, 2),
                "baseline": round(baseline, 2),
                "delta": round(value - baseline, 2),
                "z_score": _round_opt(z_score, 2),
                "severity": severity,
                "context": context,
            }
        )

    rec_stats = baselines["recovery_score"]
    hrv_stats = baselines["hrv_rmssd_ms"]
    rhr_stats = baselines["resting_heart_rate_bpm"]
    temp_stats = baselines["skin_temp_c"]
    strain_stats = baselines["strain"]

    for r in recoveries:
        d = _rec_date(r)
        if not d:
            continue
        cid = str(r["cycle_id"]) if r.get("cycle_id") is not None else None
        sl = sleep_by_cycle.get(cid) if cid else None
        ctx_parts: list[str] = []
        if r.get("hrv_rmssd_ms") is not None:
            ctx_parts.append(f"HRV {round(float(r['hrv_rmssd_ms']), 1)} ms")
        if r.get("resting_heart_rate_bpm") is not None:
            ctx_parts.append(f"RHR {round(float(r['resting_heart_rate_bpm']), 1)} bpm")
        if sl and (sl_asleep := _asleep_seconds(sl)) is not None:
            ctx_parts.append(f"sleep {round(sl_asleep / 3600.0, 2)}h")
        context = ", ".join(ctx_parts) if ctx_parts else "recovery record"

        rs = r.get("recovery_score")
        if rs is not None and rec_stats and rec_stats["std"] and rec_stats["std"] > 0:
            z = (float(rs) - rec_stats["median"]) / rec_stats["std"]
            if z < -1.5:
                _add_anomaly(
                    date_str=d,
                    metric="recovery_score",
                    value=float(rs),
                    baseline=rec_stats["median"],
                    z_score=z,
                    severity="high" if z < -2.0 else "moderate",
                    context=context,
                )

        hrv = r.get("hrv_rmssd_ms")
        if hrv is not None and hrv_stats and hrv_stats["std"] and hrv_stats["std"] > 0:
            z = (float(hrv) - hrv_stats["median"]) / hrv_stats["std"]
            if z < -1.5:
                _add_anomaly(
                    date_str=d,
                    metric="hrv_rmssd_ms",
                    value=float(hrv),
                    baseline=hrv_stats["median"],
                    z_score=z,
                    severity="high" if z < -2.0 else "moderate",
                    context=context,
                )

        rhr = r.get("resting_heart_rate_bpm")
        if rhr is not None and rhr_stats and rhr_stats["std"] and rhr_stats["std"] > 0:
            z = (float(rhr) - rhr_stats["median"]) / rhr_stats["std"]
            if z > 1.5:
                _add_anomaly(
                    date_str=d,
                    metric="resting_heart_rate_bpm",
                    value=float(rhr),
                    baseline=rhr_stats["median"],
                    z_score=z,
                    severity="high" if z > 2.0 else "moderate",
                    context=context,
                )

        temp = r.get("skin_temp_c")
        if temp is not None and temp_stats:
            delta_t = float(temp) - temp_stats["median"]
            if delta_t > 0.5:
                z = (
                    (delta_t / temp_stats["std"])
                    if (temp_stats["std"] and temp_stats["std"] > 0)
                    else None
                )
                _add_anomaly(
                    date_str=d,
                    metric="skin_temp_c",
                    value=float(temp),
                    baseline=temp_stats["median"],
                    z_score=z,
                    severity="high" if delta_t > 1.0 else "moderate",
                    context=f"skin temp +{delta_t:.2f}°C above median; {context}",
                )

    for s in primary_sleeps:
        d = _rec_date(s)
        if not d:
            continue
        asleep_s = _asleep_seconds(s)
        in_bed_s = s.get("in_bed_seconds")
        asleep_h = (asleep_s / 3600.0) if asleep_s is not None else None
        in_bed_h = (float(in_bed_s) / 3600.0) if in_bed_s is not None else None
        if asleep_h is not None and asleep_h < 5.5:
            base = baselines["sleep_hours"]["median"] if baselines["sleep_hours"] else 7.0
            _add_anomaly(
                date_str=d,
                metric="sleep_hours",
                value=asleep_h,
                baseline=base,
                z_score=None,
                severity="high" if asleep_h < 4.5 else "moderate",
                context=f"asleep {asleep_h:.2f}h (in bed {in_bed_h:.2f}h)"
                if in_bed_h is not None
                else f"asleep {asleep_h:.2f}h",
            )
        elif in_bed_h is not None and in_bed_h < 6.0:
            base = baselines["in_bed_hours"]["median"] if baselines["in_bed_hours"] else 7.5
            _add_anomaly(
                date_str=d,
                metric="in_bed_hours",
                value=in_bed_h,
                baseline=base,
                z_score=None,
                severity="moderate",
                context=f"in bed {in_bed_h:.2f}h",
            )

    for c in cycles:
        d = _local_date(c)
        st = c.get("strain")
        if not d or st is None or not strain_stats or strain_stats["p90"] is None:
            continue
        if float(st) > strain_stats["p90"]:
            z = (
                (float(st) - strain_stats["median"]) / strain_stats["std"]
                if strain_stats["std"] and strain_stats["std"] > 0
                else None
            )
            _add_anomaly(
                date_str=d,
                metric="strain",
                value=float(st),
                baseline=strain_stats["median"],
                z_score=z,
                severity="moderate",
                context=f"above 90th percentile ({strain_stats['p90']})",
            )

    anomalies.sort(key=lambda a: (a["date"], a["metric"]), reverse=True)

    # ---------- Correlations ----------
    ordered_cycles = sorted(cycles, key=lambda c: (c.get("start_utc") or "", str(c.get("id"))))
    sleep_rec_pairs: list[tuple[float, float]] = []
    bed_hrv_pairs: list[tuple[float, float]] = []
    strain_next_rec_pairs: list[tuple[float, float]] = []
    steps_next_rec_pairs: list[tuple[float, float]] = []

    for c in ordered_cycles:
        cid = str(c.get("id"))
        rec = rec_by_cycle.get(cid)
        sl = sleep_by_cycle.get(cid)
        if sl and rec:
            asleep_s = _asleep_seconds(sl)
            if asleep_s is not None and rec.get("recovery_score") is not None:
                sleep_rec_pairs.append((asleep_s / 3600.0, float(rec["recovery_score"])))
            bed_m = _shifted_bedtime_minutes(sl.get("start_local") or sl.get("start_utc"))
            if bed_m is not None and rec.get("hrv_rmssd_ms") is not None:
                bed_hrv_pairs.append((bed_m, float(rec["hrv_rmssd_ms"])))

    for i in range(len(ordered_cycles) - 1):
        curr_c = ordered_cycles[i]
        next_c = ordered_cycles[i + 1]
        d1 = _local_date(curr_c)
        d2 = _local_date(next_c)
        if d1 and d2:
            gap_days = (_parse_date(d2) - _parse_date(d1)).days
            if gap_days > 2:
                continue
        next_rec = rec_by_cycle.get(str(next_c.get("id")))
        if not next_rec or next_rec.get("recovery_score") is None:
            continue
        next_score = float(next_rec["recovery_score"])
        if curr_c.get("strain") is not None:
            strain_next_rec_pairs.append((float(curr_c["strain"]), next_score))
        if curr_c.get("step_count") is not None:
            steps_next_rec_pairs.append((float(curr_c["step_count"]), next_score))

    correlations: dict[str, Any] = {
        "sleep_duration_to_next_day_recovery": _correlation_summary(
            sleep_rec_pairs,
            pairing="cycle sleep asleep_hours -> that morning's recovery_score",
        ),
        "strain_to_next_day_recovery": _correlation_summary(
            strain_next_rec_pairs,
            pairing="day cycle strain -> next cycle recovery_score",
        ),
        "bedtime_to_next_day_hrv": _correlation_summary(
            bed_hrv_pairs,
            pairing="cycle sleep bedtime_local (midnight-shifted mins) -> that morning's hrv_rmssd_ms",
        ),
        "steps_to_next_day_recovery": _correlation_summary(
            steps_next_rec_pairs,
            pairing="day cycle step_count -> next cycle recovery_score",
        ),
    }

    return {
        "window": {"start": start_s, "end": end_s, "days": days},
        "counts": {
            "cycles": len(cycles),
            "recoveries": len(recoveries),
            "sleeps": len(sleeps),
            "primary_sleeps": len(primary_sleeps),
            "naps": len(naps),
            "workouts": len(workouts),
        },
        "excluded_unscored": excluded_unscored,
        "baselines": baselines,
        "sleep_timing": sleep_timing,
        "training_load": training_load,
        "streaks": streaks,
        "anomalies": anomalies,
        "correlations": correlations,
    }


def _baseline_cmp(today_val: float | None, stats: dict[str, Any] | None) -> dict[str, Any] | None:
    if today_val is None or stats is None:
        return None
    med = stats["median"]
    std = stats.get("std")
    z = ((today_val - med) / std) if (std and std > 0) else None
    return {
        "today": round(today_val, 2),
        "baseline_30d_median": med,
        "delta": round(today_val - med, 2),
        "z_score": _round_opt(z, 2),
    }


def _assemble_day_from_store(store: WhoopStore, target_date: str) -> dict[str, Any]:
    d_obj = _parse_date(target_date)
    q_start = _iso_bound(d_obj - timedelta(days=1))
    q_end = _iso_bound(d_obj + timedelta(days=2))

    cycles = store.query_range("cycles", start=q_start, end=q_end)
    matching_cycles = [c for c in cycles if _local_date(c) == target_date]
    cycle_flat = matching_cycles[0] if matching_cycles else None
    cycle_id = cycle_flat.get("id") if cycle_flat else None

    recovery_flat = None
    sleep_flat = None
    naps_flat: list[dict[str, Any]] = []
    if cycle_id is not None:
        recs = store.query_by_cycle_id("recoveries", cycle_id=int(cycle_id))
        recovery_flat = recs[0] if recs else None
        cycle_sleeps = store.query_by_cycle_id("sleeps", cycle_id=int(cycle_id))
        non_naps = [s for s in cycle_sleeps if not s.get("nap")]
        naps_flat = [s for s in cycle_sleeps if s.get("nap")]
        if non_naps:
            non_naps.sort(key=lambda s: s.get("in_bed_seconds") or 0, reverse=True)
            sleep_flat = non_naps[0]

    workouts = store.query_range("workouts", start=q_start, end=q_end)
    workouts_flat = [w for w in workouts if _local_date(w) == target_date]
    workouts_flat.sort(key=lambda w: w.get("start_utc") or "")

    return {
        "date": target_date,
        "cycle": cycle_flat,
        "recovery": recovery_flat,
        "sleep": sleep_flat,
        "naps": naps_flat,
        "workouts": workouts_flat,
        "score_states": {
            "cycle": cycle_flat.get("score_state") if cycle_flat else None,
            "recovery": recovery_flat.get("score_state") if recovery_flat else None,
            "sleep": sleep_flat.get("score_state") if sleep_flat else None,
        },
    }


def build_today_briefing(
    store: WhoopStore,
    *,
    date: str | None = None,
) -> dict[str, Any]:
    """Build a morning/today briefing joining day records with 30d baselines and flags."""
    if date is not None:
        target_date = _parse_date(date).isoformat()
    else:
        latest = store.query_range("cycles", start=None, end=None, limit=1)
        latest_date = _local_date(latest[0]) if latest else None
        target_date = latest_date or datetime.now(UTC).date().isoformat()

    day = _assemble_day_from_store(store, target_date)
    trends = compute_trends(store, days=30, end_date=target_date)
    b = trends["baselines"]

    cycle = day["cycle"]
    recovery = day["recovery"]
    sleep = day["sleep"]

    asleep_h = (a / 3600.0) if (sleep and (a := _asleep_seconds(sleep)) is not None) else None
    debt_h = _sleep_debt_hours(sleep) if sleep else None

    baseline_comparison: dict[str, Any] = {
        "recovery_score": _baseline_cmp(
            float(recovery["recovery_score"])
            if recovery and recovery.get("recovery_score") is not None
            else None,
            b["recovery_score"],
        ),
        "hrv_rmssd_ms": _baseline_cmp(
            float(recovery["hrv_rmssd_ms"])
            if recovery and recovery.get("hrv_rmssd_ms") is not None
            else None,
            b["hrv_rmssd_ms"],
        ),
        "resting_heart_rate_bpm": _baseline_cmp(
            float(recovery["resting_heart_rate_bpm"])
            if recovery and recovery.get("resting_heart_rate_bpm") is not None
            else None,
            b["resting_heart_rate_bpm"],
        ),
        "skin_temp_c": _baseline_cmp(
            float(recovery["skin_temp_c"])
            if recovery and recovery.get("skin_temp_c") is not None
            else None,
            b["skin_temp_c"],
        ),
        "sleep_hours": _baseline_cmp(asleep_h, b["sleep_hours"]),
        "strain": _baseline_cmp(
            float(cycle["strain"]) if cycle and cycle.get("strain") is not None else None,
            b["strain"],
        ),
        "step_count": _baseline_cmp(
            float(cycle["step_count"]) if cycle and cycle.get("step_count") is not None else None,
            b["step_count"],
        ),
    }

    flags: list[str] = []
    rec_cmp = baseline_comparison["recovery_score"]
    if (
        recovery and recovery.get("recovery_score") is not None and recovery["recovery_score"] < 34
    ) or (rec_cmp and rec_cmp["z_score"] is not None and rec_cmp["z_score"] < -1.5):
        flags.append("low_recovery")
    hrv_cmp = baseline_comparison["hrv_rmssd_ms"]
    if hrv_cmp and hrv_cmp["z_score"] is not None and hrv_cmp["z_score"] < -1.5:
        flags.append("low_hrv")
    rhr_cmp = baseline_comparison["resting_heart_rate_bpm"]
    if rhr_cmp and rhr_cmp["z_score"] is not None and rhr_cmp["z_score"] > 1.5:
        flags.append("elevated_rhr")
    temp_cmp = baseline_comparison["skin_temp_c"]
    if temp_cmp and temp_cmp["delta"] > 0.5:
        flags.append("elevated_skin_temp")
    if asleep_h is not None and asleep_h < 5.5:
        flags.append("short_sleep")
    if debt_h is not None and debt_h >= 1.5:
        flags.append("high_sleep_debt")
    acwr_val = trends["training_load"].get("acwr_7d_28d")
    if acwr_val is not None and acwr_val > 1.3:
        flags.append("high_acwr")
    if any(state == "PENDING_SCORE" for state in day["score_states"].values()):
        flags.append("pending_score")

    readiness_zone = _readiness_zone(
        float(recovery["recovery_score"])
        if recovery and recovery.get("recovery_score") is not None
        else None
    )

    return {
        "date": target_date,
        "readiness_zone": readiness_zone,
        "score_states": day["score_states"],
        "cycle": cycle,
        "recovery": recovery,
        "sleep": sleep,
        "naps": day["naps"],
        "workouts": day["workouts"],
        "baseline_comparison": baseline_comparison,
        "training_load_acwr": {
            "acute_7d_avg_strain": trends["training_load"]["acute_7d_avg_strain"],
            "chronic_28d_avg_strain": trends["training_load"]["chronic_28d_avg_strain"],
            "acwr_7d_28d": acwr_val,
            "acwr_status": trends["training_load"]["acwr_status"],
        },
        "flags": flags,
    }
