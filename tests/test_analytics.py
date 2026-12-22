"""Tests for ``whoop_analytics`` — deterministic baselines, timing, ACWR, anomalies, correlations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from whoop_analytics import (
    _minutes_to_hhmm,
    _shifted_bedtime_minutes,
    build_today_briefing,
    compute_trends,
)
from whoop_models import Cycle, Recovery, Sleep, Workout
from whoop_store import WhoopStore


def _seed_30_days(store: WhoopStore, end_date: str = "2026-12-20") -> None:
    end_d = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=UTC)
    for i in range(30):
        day = end_d - timedelta(days=29 - i)
        d_str = day.strftime("%Y-%m-%d")
        cid = 1000 + i

        # Day i's sleep starts near midnight on prev day or early AM in IST (+05:30).
        # Alternate 23:40 and 00:20 local to verify midnight-crossing circular stats!
        prev_day = (day - timedelta(days=1)).strftime("%Y-%m-%d")
        # 23:40 IST (18:10 UTC prev day) vs 00:20 IST (18:50 UTC prev day)
        sl_start_utc = f"{prev_day}T18:10:00.000Z" if i % 2 == 0 else f"{prev_day}T18:50:00.000Z"
        sl_end_utc = f"{d_str}T01:50:00.000Z"  # 07:20 IST

        # Make sleep longer on even days and strain higher in the last 7 days.
        is_last_day = i == 29
        is_recent_7 = i >= 23
        # Add one PENDING_SCORE cycle on day 5 to verify exclusion.
        score_state = "PENDING_SCORE" if i == 5 else "SCORED"

        strain = 18.0 if is_last_day else (15.0 if is_recent_7 else 10.0)
        steps = 14000 if i % 2 == 0 else 6000
        # Vary recovery: spike low on last day, higher after long sleep / low strain.
        if is_last_day:
            rec_score = 28.0
            hrv = 25.0
            rhr = 72.0
            skin_temp = 35.1
            asleep_h = 4.5
            debt_s = 7200 * 1000  # 2h
        else:
            rec_score = 80.0 if i % 2 == 0 else 58.0
            hrv = 62.0 if i % 2 == 0 else 48.0
            rhr = 54.0 if i % 2 == 0 else 58.0
            skin_temp = 34.0
            asleep_h = 7.8 if i % 2 == 0 else 6.2
            debt_s = 1800 * 1000  # 0.5h

        updated = f"{d_str}T12:00:00.000Z"
        c_raw = {
            "id": cid,
            "start": f"{d_str}T01:50:00.000Z",
            "end": f"{d_str}T18:00:00.000Z",
            "timezone_offset": "+05:30",
            "updated_at": updated,
            "score_state": score_state,
            "step_count": steps,
            "score": {
                "strain": strain,
                "kilojoule": 8368.0,
                "average_heart_rate": 68,
                "max_heart_rate": 165,
            }
            if score_state == "SCORED"
            else None,
        }
        store.upsert_records("cycles", [(c_raw, Cycle.model_validate(c_raw).flatten())])

        r_raw = {
            "cycle_id": cid,
            "sleep_id": f"sl-{cid}",
            "updated_at": updated,
            "score_state": "SCORED",
            "score": {
                "recovery_score": rec_score,
                "resting_heart_rate": rhr,
                "hrv_rmssd_milli": hrv,
                "spo2_percentage": 97.0,
                "skin_temp_celsius": skin_temp,
                "user_calibrating": False,
            },
        }
        store.upsert_records("recoveries", [(r_raw, Recovery.model_validate(r_raw).flatten())])

        asleep_ms = int(asleep_h * 3600 * 1000)
        sl_raw = {
            "id": f"sl-{cid}",
            "cycle_id": cid,
            "start": sl_start_utc,
            "end": sl_end_utc,
            "timezone_offset": "+05:30",
            "nap": False,
            "updated_at": updated,
            "score_state": "SCORED",
            "score": {
                "respiratory_rate": 14.0,
                "sleep_consistency_percentage": 82.0,
                "sleep_efficiency_percentage": 92.0,
                "sleep_performance_percentage": 85.0,
                "sleep_needed": {
                    "baseline_milli": 28000000,
                    "need_from_recent_nap_milli": 0,
                    "need_from_recent_strain_milli": 600000,
                    "need_from_sleep_debt_milli": debt_s,
                },
                "stage_summary": {
                    "disturbance_count": 4,
                    "sleep_cycle_count": 5,
                    "total_awake_time_milli": 1800000,
                    "total_in_bed_time_milli": asleep_ms + 1800000,
                    "total_light_sleep_time_milli": asleep_ms // 2,
                    "total_no_data_time_milli": 0,
                    "total_rem_sleep_time_milli": asleep_ms // 4,
                    "total_slow_wave_sleep_time_milli": asleep_ms // 4,
                },
            },
        }
        store.upsert_records("sleeps", [(sl_raw, Sleep.model_validate(sl_raw).flatten())])

        if i == 10:
            nap_raw = {
                "id": f"nap-{cid}",
                "cycle_id": cid,
                "start": f"{d_str}T09:00:00.000Z",
                "end": f"{d_str}T09:30:00.000Z",
                "timezone_offset": "+05:30",
                "nap": True,
                "updated_at": updated,
                "score_state": "SCORED",
                "score": {
                    "stage_summary": {
                        "total_in_bed_time_milli": 1800000,
                        "total_light_sleep_time_milli": 1500000,
                        "total_rem_sleep_time_milli": 0,
                        "total_slow_wave_sleep_time_milli": 0,
                        "total_awake_time_milli": 300000,
                    }
                },
            }
            store.upsert_records("sleeps", [(nap_raw, Sleep.model_validate(nap_raw).flatten())])

        if i % 3 == 0:
            w_raw = {
                "id": f"w-{cid}",
                "start": f"{d_str}T12:00:00.000Z",
                "end": f"{d_str}T12:45:00.000Z",
                "timezone_offset": "+05:30",
                "sport_id": 0,
                "sport_name": "running",
                "updated_at": updated,
                "score_state": "SCORED",
                "score": {
                    "strain": 12.0,
                    "kilojoule": 2000.0,
                    "average_heart_rate": 148,
                    "max_heart_rate": 176,
                    "zone_durations": {
                        "zone_zero_milli": 0,
                        "zone_one_milli": 300000,
                        "zone_two_milli": 1200000,
                        "zone_three_milli": 600000,
                        "zone_four_milli": 500000,
                        "zone_five_milli": 100000,
                    },
                },
            }
            store.upsert_records("workouts", [(w_raw, Workout.model_validate(w_raw).flatten())])


@pytest.fixture
def seeded_store(tmp_path: Path) -> WhoopStore:
    s = WhoopStore(str(tmp_path / "whoop.db"))
    s.init_schema()
    _seed_30_days(s)
    yield s
    s.close()


def test_shifted_bedtime_crosses_midnight():
    assert _shifted_bedtime_minutes("2026-12-19T23:40:00+05:30") == pytest.approx(1420.0)
    assert _shifted_bedtime_minutes("2026-12-20T00:20:00+05:30") == pytest.approx(1460.0)
    assert _minutes_to_hhmm(1440.0) == "00:00"


def test_compute_trends_baselines_exclusions_and_timing(seeded_store: WhoopStore):
    out = compute_trends(seeded_store, days=30, end_date="2026-12-20")

    assert out["window"] == {"start": "2026-11-21", "end": "2026-12-20", "days": 30}
    assert out["counts"]["cycles"] == 29
    assert out["excluded_unscored"]["cycles"] == 1
    assert out["counts"]["primary_sleeps"] == 30
    assert out["counts"]["naps"] == 1
    assert out["counts"]["workouts"] == 10

    # Circular bedtime median of alternating 23:40 and 00:20 is 00:00 (std=20 min, NOT ~11.5h!).
    timing = out["sleep_timing"]
    assert timing["median_bedtime_local"] == "00:00"
    assert timing["bedtime_std_minutes"] == pytest.approx(20.0, abs=0.5)
    assert timing["consistency_label"] == "very_consistent"

    # Steps baseline included from WHOOP v2 step_count.
    # Day 5 (odd -> 6000) is PENDING_SCORE and excluded, leaving 15x14000 vs 14x6000.
    assert out["baselines"]["step_count"]["median"] == 14000

    # ACWR: recent 7d has elevated strain (15..18 vs 10 earlier).
    load = out["training_load"]
    assert load["acwr_7d_28d"] > 1.3
    assert load["acwr_status"] in {"caution", "high_risk"}
    assert load["workout_count"] == 10
    assert load["sports"] == {"running": 10}
    assert load["zone_two_pct"] > 0
    assert load["high_intensity_pct"] > 0


def test_compute_trends_anomalies_and_correlations(seeded_store: WhoopStore):
    out = compute_trends(seeded_store, days=30, end_date="2026-12-20")

    # Last day (2026-12-20) has low recovery, low HRV, elevated RHR, skin temp spike, short sleep.
    last_day_metrics = {a["metric"] for a in out["anomalies"] if a["date"] == "2026-12-20"}
    assert {
        "recovery_score",
        "hrv_rmssd_ms",
        "resting_heart_rate_bpm",
        "skin_temp_c",
        "sleep_hours",
    }.issubset(last_day_metrics)

    corrs = out["correlations"]
    sleep_corr = corrs["sleep_duration_to_next_day_recovery"]
    assert sleep_corr["status"] == "ok"
    assert sleep_corr["pairs"] >= 20
    assert sleep_corr["pearson_r"] > 0.8
    assert sleep_corr["gap"] > 0

    strain_corr = corrs["strain_to_next_day_recovery"]
    assert strain_corr["status"] == "ok"
    steps_corr = corrs["steps_to_next_day_recovery"]
    assert steps_corr["status"] == "ok"
    bed_corr = corrs["bedtime_to_next_day_hrv"]
    assert bed_corr["status"] == "ok"


def test_compute_trends_insufficient_correlation_data(tmp_path: Path):
    s = WhoopStore(str(tmp_path / "small.db"))
    s.init_schema()
    for i in range(5):
        d = f"2026-12-{10 + i:02d}"
        c_raw = {
            "id": i,
            "start": f"{d}T06:00:00Z",
            "end": f"{d}T22:00:00Z",
            "timezone_offset": "+00:00",
            "updated_at": f"{d}T22:05:00Z",
            "score_state": "SCORED",
            "score": {
                "strain": 8.0,
                "kilojoule": 6000.0,
                "average_heart_rate": 65,
                "max_heart_rate": 140,
            },
        }
        s.upsert_records("cycles", [(c_raw, Cycle.model_validate(c_raw).flatten())])
    out = compute_trends(s, days=14, end_date="2026-12-20")
    assert (
        out["correlations"]["sleep_duration_to_next_day_recovery"]["status"] == "insufficient_data"
    )
    s.close()


def test_compute_trends_validates_inputs(seeded_store: WhoopStore):
    with pytest.raises(ValueError):
        compute_trends(seeded_store, days=3)
    with pytest.raises(ValueError):
        compute_trends(seeded_store, days=500)
    with pytest.raises(ValueError):
        compute_trends(seeded_store, end_date="bad-date")


def test_build_today_briefing_flags(seeded_store: WhoopStore):
    brief = build_today_briefing(seeded_store, date="2026-12-20")
    assert brief["date"] == "2026-12-20"
    assert brief["readiness_zone"] == "red"
    assert brief["baseline_comparison"]["recovery_score"]["today"] == 28.0
    assert brief["baseline_comparison"]["step_count"]["today"] == 6000.0
    assert {
        "low_recovery",
        "low_hrv",
        "elevated_rhr",
        "elevated_skin_temp",
        "short_sleep",
        "high_sleep_debt",
        "high_acwr",
    }.issubset(set(brief["flags"]))


def test_round_opt_normalizes_negative_zero_and_z_score_keeps_two_decimals(tmp_path: Path):
    import math

    from whoop_analytics import _round_opt

    val = _round_opt(-0.001, 2)
    assert val == 0.0
    assert math.copysign(1.0, val) > 0

    # Seed 30 days where recent 7d step median differs slightly from 30d median (0 < |z| < 0.5).
    s = WhoopStore(str(tmp_path / "steps.db"))
    s.init_schema()
    end_d = datetime.strptime("2026-12-20", "%Y-%m-%d").replace(tzinfo=UTC)
    for i in range(30):
        day = end_d - timedelta(days=29 - i)
        d_str = day.strftime("%Y-%m-%d")
        # 8x4000, 7x7500 (recent 7d), 15x8500 -> median 8000, std ~1800, z7 ~ -0.28.
        steps = 7500 if i >= 23 else (4000 if i < 8 else 8500)
        c_raw = {
            "id": 2000 + i,
            "start": f"{d_str}T06:00:00Z",
            "end": f"{d_str}T22:00:00Z",
            "timezone_offset": "+00:00",
            "updated_at": f"{d_str}T22:05:00Z",
            "score_state": "SCORED",
            "step_count": steps,
            "score": {
                "strain": 10.0,
                "kilojoule": 7000.0,
                "average_heart_rate": 65,
                "max_heart_rate": 140,
            },
        }
        s.upsert_records("cycles", [(c_raw, Cycle.model_validate(c_raw).flatten())])

    trends = compute_trends(s, days=30, end_date="2026-12-20")
    z7 = trends["baselines"]["step_count"]["z_score_7d"]
    assert z7 is not None
    assert z7 != 0.0
    assert abs(z7) < 0.5
    assert round(z7, 2) == z7
    s.close()
