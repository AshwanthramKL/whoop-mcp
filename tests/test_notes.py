"""Tests for ``whoop_notes`` — Markdown/Obsidian rendering, surgical merge, vault sync, CLI."""

from __future__ import annotations

from pathlib import Path

import pytest

from whoop_models import Cycle, Recovery, Sleep, Workout
from whoop_notes import (
    MARKER_END,
    MARKER_START,
    main,
    merge_into_note,
    render_daily_note,
    sync_notes_directory,
)
from whoop_store import WhoopStore


def _sample_summary(
    date_str: str = "2026-12-20", *, rec_score: float = 78.0, state: str = "SCORED"
) -> dict:
    return {
        "date": date_str,
        "cycle": {
            "id": 100,
            "start_utc": f"{date_str}T01:30:00.000Z",
            "end_utc": f"{date_str}T18:00:00.000Z",
            "start_local": f"{date_str}T07:00:00+05:30",
            "end_local": f"{date_str}T23:30:00+05:30",
            "score_state": state,
            "strain": 13.4 if state == "SCORED" else None,
            "calories": 2450 if state == "SCORED" else None,
            "step_count": 11234,
        },
        "recovery": {
            "cycle_id": 100,
            "sleep_id": "s1",
            "score_state": state,
            "recovery_score": rec_score if state == "SCORED" else None,
            "resting_heart_rate_bpm": 52.0 if state == "SCORED" else None,
            "hrv_rmssd_ms": 68.5 if state == "SCORED" else None,
            "spo2_pct": 97.2 if state == "SCORED" else None,
            "skin_temp_c": 33.9 if state == "SCORED" else None,
        },
        "sleep": {
            "id": "s1",
            "cycle_id": 100,
            "start_utc": "2026-12-19T18:10:00.000Z",
            "end_utc": f"{date_str}T01:30:00.000Z",
            "start_local": "2026-12-19T23:40:00+05:30",
            "end_local": f"{date_str}T07:00:00+05:30",
            "nap": False,
            "score_state": state,
            "in_bed_seconds": 26400.0 if state == "SCORED" else None,
            "light_sleep_seconds": 12000.0 if state == "SCORED" else None,
            "rem_sleep_seconds": 6000.0 if state == "SCORED" else None,
            "deep_sleep_seconds": 6600.0 if state == "SCORED" else None,
            "sleep_performance_pct": 89.0 if state == "SCORED" else None,
            "sleep_efficiency_pct": 93.0 if state == "SCORED" else None,
        },
        "naps": [
            {
                "id": "nap1",
                "start_local": f"{date_str}T14:00:00+05:30",
                "in_bed_seconds": 1500.0,
                "nap": True,
            }
        ],
        "workouts": [
            {
                "id": "w1",
                "sport_name": "running",
                "start_local": f"{date_str}T08:00:00+05:30",
                "end_local": f"{date_str}T08:45:00+05:30",
                "strain": 10.2,
                "avg_hr_bpm": 152,
                "calories": 520,
            }
        ],
        "score_states": {"cycle": state, "recovery": state, "sleep": state},
    }


@pytest.mark.parametrize("style", ["full", "compact", "callout"])
def test_render_daily_note_styles(style: str):
    baselines = {
        "recovery_score": {"median": 65.0},
        "hrv_rmssd_ms": {"median": 55.0},
        "resting_heart_rate_bpm": {"median": 55.0},
        "strain": {"median": 11.0},
    }
    rendered = render_daily_note(_sample_summary(), baselines=baselines, style=style)
    assert rendered["has_data"] is True
    assert MARKER_START in rendered["section"]
    assert MARKER_END in rendered["section"]
    assert rendered["properties"]["whoop_recovery"] == 78
    assert rendered["properties"]["whoop_recovery_zone"] == "green"
    assert rendered["properties"]["whoop_steps"] == 11234
    assert rendered["properties"]["whoop_workouts"] == ["running"]
    assert 'whoop_bedtime: "23:40"' in rendered["frontmatter"]
    assert "11,234" in rendered["section"]
    if style == "callout":
        assert "> [!info] WHOOP — 2026-12-20" in rendered["section"]
    if style == "full":
        assert "+13% vs 30d" in rendered["section"]
        assert "Naps:" in rendered["section"]


def test_merge_into_note_preserves_user_content_and_is_idempotent():
    existing = (
        "---\n"
        "tags:\n"
        "  - daily\n"
        "  - journal\n"
        "mood: focused\n"
        "# user comment\n"
        "whoop_recovery: 40\n"
        "whoop_old_key: stale\n"
        "---\n\n"
        "# Daily Log\n\n"
        "Met with [[Alex]] about the launch.\n"
    )
    rendered = render_daily_note(_sample_summary(rec_score=78.0))
    merged = merge_into_note(existing, rendered)

    # Non-whoop frontmatter preserved verbatim (including multiline list + comment).
    assert "tags:\n  - daily\n  - journal" in merged
    assert "mood: focused" in merged
    assert "# user comment" in merged
    # Stale whoop_* replaced by fresh values.
    assert "whoop_old_key" not in merged
    assert "whoop_recovery: 78" in merged
    assert "whoop_recovery: 40" not in merged
    # User body + wikilink preserved.
    assert "Met with [[Alex]] about the launch." in merged
    assert MARKER_START in merged and MARKER_END in merged

    # Idempotent on second call.
    assert merge_into_note(merged, rendered) == merged


def test_merge_replaces_pending_with_scored_in_place():
    pending = render_daily_note(_sample_summary(state="PENDING_SCORE"))
    scored = render_daily_note(_sample_summary(rec_score=84.0, state="SCORED"))
    initial = "# My Day\n\nThoughts here.\n"

    after_pending = merge_into_note(initial, pending)
    assert "PENDING_SCORE" in after_pending
    assert after_pending.count(MARKER_START) == 1

    after_scored = merge_into_note(after_pending, scored)
    assert "PENDING_SCORE" not in after_scored
    assert "whoop_recovery: 84" in after_scored
    assert after_scored.count(MARKER_START) == 1
    assert "Thoughts here." in after_scored


def _seed_store_for_notes(store: WhoopStore) -> None:
    d_str = "2026-12-20"
    c_raw = {
        "id": 500,
        "start": f"{d_str}T01:30:00.000Z",
        "end": f"{d_str}T18:00:00.000Z",
        "timezone_offset": "+05:30",
        "updated_at": f"{d_str}T18:05:00.000Z",
        "score_state": "SCORED",
        "step_count": 9500,
        "score": {
            "strain": 12.0,
            "kilojoule": 8000.0,
            "average_heart_rate": 66,
            "max_heart_rate": 160,
        },
    }
    store.upsert_records("cycles", [(c_raw, Cycle.model_validate(c_raw).flatten())])
    r_raw = {
        "cycle_id": 500,
        "sleep_id": "s500",
        "updated_at": f"{d_str}T02:00:00.000Z",
        "score_state": "SCORED",
        "score": {
            "recovery_score": 73.0,
            "resting_heart_rate": 54.0,
            "hrv_rmssd_milli": 61.0,
            "spo2_percentage": 97.5,
            "skin_temp_celsius": 33.8,
            "user_calibrating": False,
        },
    }
    store.upsert_records("recoveries", [(r_raw, Recovery.model_validate(r_raw).flatten())])
    s_raw = {
        "id": "s500",
        "cycle_id": 500,
        "start": "2026-12-19T18:00:00.000Z",
        "end": f"{d_str}T01:30:00.000Z",
        "timezone_offset": "+05:30",
        "nap": False,
        "updated_at": f"{d_str}T02:00:00.000Z",
        "score_state": "SCORED",
        "score": {
            "stage_summary": {
                "total_in_bed_time_milli": 27000000,
                "total_light_sleep_time_milli": 13500000,
                "total_rem_sleep_time_milli": 6000000,
                "total_slow_wave_sleep_time_milli": 6000000,
                "total_awake_time_milli": 1500000,
            }
        },
    }
    store.upsert_records("sleeps", [(s_raw, Sleep.model_validate(s_raw).flatten())])
    w_raw = {
        "id": "w500",
        "start": f"{d_str}T10:00:00.000Z",
        "end": f"{d_str}T10:45:00.000Z",
        "timezone_offset": "+05:30",
        "sport_id": 63,
        "sport_name": "walking",
        "updated_at": f"{d_str}T11:00:00.000Z",
        "score_state": "SCORED",
        "score": {
            "strain": 5.5,
            "kilojoule": 600.0,
            "average_heart_rate": 112,
            "max_heart_rate": 135,
        },
    }
    store.upsert_records("workouts", [(w_raw, Workout.model_validate(w_raw).flatten())])


def test_sync_notes_directory_dry_run_create_and_unchanged(tmp_path: Path):
    store = WhoopStore(str(tmp_path / "whoop.db"))
    store.init_schema()
    _seed_store_for_notes(store)
    vault = tmp_path / "vault"

    # Dry run writes nothing.
    dry = sync_notes_directory(
        store,
        notes_dir=str(vault),
        start="2026-12-19",
        end="2026-12-20",
        filename_template="{year}/{month}/{date}.md",
        dry_run=True,
    )
    assert dry["status"] == "success"
    assert dry["counts"] == {"created": 1, "updated": 0, "unchanged": 0, "skipped_empty": 1}
    assert not (vault / "2026" / "12" / "2026-12-20.md").exists()

    # Real run creates nested subdir note.
    run1 = sync_notes_directory(
        store,
        notes_dir=str(vault),
        start="2026-12-19",
        end="2026-12-20",
        filename_template="{year}/{month}/{date}.md",
    )
    assert run1["counts"] == {"created": 1, "updated": 0, "unchanged": 0, "skipped_empty": 1}
    note_path = vault / "2026" / "12" / "2026-12-20.md"
    assert note_path.is_file()
    assert "whoop_recovery: 73" in note_path.read_text(encoding="utf-8")

    # Second run is a clean no-op.
    run2 = sync_notes_directory(
        store,
        notes_dir=str(vault),
        start="2026-12-19",
        end="2026-12-20",
        filename_template="{year}/{month}/{date}.md",
    )
    assert run2["counts"] == {"created": 0, "updated": 0, "unchanged": 1, "skipped_empty": 1}
    store.close()


def test_sync_notes_rejects_path_traversal(tmp_path: Path):
    store = WhoopStore(str(tmp_path / "whoop.db"))
    store.init_schema()
    _seed_store_for_notes(store)
    res = sync_notes_directory(
        store,
        notes_dir=str(tmp_path / "vault"),
        start="2026-12-20",
        end="2026-12-20",
        filename_template="../escape-{date}.md",
    )
    assert res["error"]["code"] == "VALIDATION_ERROR"
    store.close()


def test_cli_help_and_no_sync(tmp_path: Path, monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    assert "whoop-mcp-sync-notes" in capsys.readouterr().out

    db_path = tmp_path / "whoop.db"
    monkeypatch.setenv("WHOOP_DB_PATH", str(db_path))
    with WhoopStore(str(db_path)) as store:
        _seed_store_for_notes(store)

    vault = tmp_path / "notes"
    rc = main(["--dir", str(vault), "--start", "2026-12-20", "--end", "2026-12-20", "--no-sync"])
    assert rc == 0
    assert (vault / "2026-12-20.md").is_file()
