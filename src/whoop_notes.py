"""
Idempotent Markdown / Obsidian daily-note sync engine for WHOOP data.

Renders flattened WHOOP daily summaries into clean Markdown sections and
flat ``whoop_*`` YAML frontmatter properties, merges surgically into
existing daily notes without clobbering user prose or non-``whoop_*``
frontmatter keys, and provides the ``whoop-mcp-sync-notes`` console CLI.

Library functions never print to stdout (safe inside the stdio MCP server).
Only :func:`main` (the standalone CLI entry point) writes to stdout/stderr.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from whoop_analytics import (
    _asleep_seconds,
    _assemble_day_from_store,
    _readiness_zone,
    compute_trends,
)
from whoop_store import RECORD_TABLES, WhoopStore

__all__ = [
    "MARKER_END",
    "MARKER_START",
    "VALID_STYLES",
    "WHOOP_PROP_PREFIX",
    "main",
    "merge_into_note",
    "render_daily_note",
    "sync_notes_directory",
]

MARKER_START = "<!-- whoop-mcp:start -->"
MARKER_END = "<!-- whoop-mcp:end -->"
VALID_STYLES = ("full", "compact", "callout")
WHOOP_PROP_PREFIX = "whoop_"

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_ZONE_EMOJI = {"green": "🟢", "yellow": "🟡", "red": "🔴"}


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "endpoint": "sync_whoop_notes"}}


def _parse_date(s: str) -> datetime:
    try:
        return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=UTC)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"date must be YYYY-MM-DD: {s!r}") from exc


def _fmt_hhmm(local_or_utc: str | None) -> str | None:
    if not local_or_utc or "T" not in local_or_utc:
        return None
    try:
        dt = datetime.fromisoformat(local_or_utc.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.strftime("%H:%M")


def _fmt_duration(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    total_min = round(seconds / 60.0)
    hh, mm = divmod(total_min, 60)
    if hh > 0:
        return f"{hh}h {mm:02d}m"
    return f"{mm}m"


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # Clean formatting without unnecessary trailing zeros
        return f"{value:.2f}".rstrip("0").rstrip(".") if "." in f"{value:.2f}" else f"{value:.2f}"
    if isinstance(value, list):
        items = [_yaml_scalar(v) for v in value]
        return "[" + ", ".join(items) + "]"
    s = str(value)
    needs_quote = (
        s == ""
        or any(ch in s for ch in (":", "#", '"', "'", "[", "]", "{", "}", "\n", ","))
        or s.lower() in {"true", "false", "null", "yes", "no", "on", "off"}
        or bool(re.match(r"^\d{4}-\d{2}-\d{2}$", s))
        or bool(re.match(r"^\d{2}:\d{2}$", s))
    )
    if needs_quote:
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return s


def _build_properties(summary: dict[str, Any]) -> dict[str, Any]:
    cycle = summary.get("cycle") or {}
    rec = summary.get("recovery") or {}
    sleep = summary.get("sleep") or {}
    workouts = summary.get("workouts") or []
    score_states = summary.get("score_states") or {}

    rec_score = rec.get("recovery_score")
    zone = _readiness_zone(float(rec_score)) if rec_score is not None else None
    asleep_s = _asleep_seconds(sleep) if sleep else None
    in_bed_s = sleep.get("in_bed_seconds") if sleep else None

    bedtime = _fmt_hhmm(sleep.get("start_local") or sleep.get("start_utc")) if sleep else None
    waketime = _fmt_hhmm(sleep.get("end_local") or sleep.get("end_utc")) if sleep else None

    workout_labels: list[str] = []
    for w in workouts:
        name = w.get("sport_name") or f"sport_{w.get('sport_id', 'unknown')}"
        workout_labels.append(str(name))

    primary_state = (
        score_states.get("recovery")
        or score_states.get("sleep")
        or score_states.get("cycle")
        or cycle.get("score_state")
    )

    candidates: list[tuple[str, Any]] = [
        ("whoop_date", summary.get("date")),
        ("whoop_recovery", round(float(rec_score)) if rec_score is not None else None),
        ("whoop_recovery_zone", zone),
        (
            "whoop_hrv_ms",
            round(float(rec["hrv_rmssd_ms"]), 1) if rec.get("hrv_rmssd_ms") is not None else None,
        ),
        (
            "whoop_rhr_bpm",
            round(float(rec["resting_heart_rate_bpm"]), 1)
            if rec.get("resting_heart_rate_bpm") is not None
            else None,
        ),
        (
            "whoop_spo2_pct",
            round(float(rec["spo2_pct"]), 1) if rec.get("spo2_pct") is not None else None,
        ),
        (
            "whoop_skin_temp_c",
            round(float(rec["skin_temp_c"]), 2) if rec.get("skin_temp_c") is not None else None,
        ),
        ("whoop_sleep_hours", round(asleep_s / 3600.0, 2) if asleep_s is not None else None),
        (
            "whoop_in_bed_hours",
            round(float(in_bed_s) / 3600.0, 2) if in_bed_s is not None else None,
        ),
        (
            "whoop_sleep_performance_pct",
            round(float(sleep["sleep_performance_pct"]), 1)
            if sleep.get("sleep_performance_pct") is not None
            else None,
        ),
        (
            "whoop_sleep_efficiency_pct",
            round(float(sleep["sleep_efficiency_pct"]), 1)
            if sleep.get("sleep_efficiency_pct") is not None
            else None,
        ),
        ("whoop_bedtime", bedtime),
        ("whoop_waketime", waketime),
        (
            "whoop_deep_sleep_min",
            round(float(sleep["deep_sleep_seconds"]) / 60.0)
            if sleep.get("deep_sleep_seconds") is not None
            else None,
        ),
        (
            "whoop_rem_sleep_min",
            round(float(sleep["rem_sleep_seconds"]) / 60.0)
            if sleep.get("rem_sleep_seconds") is not None
            else None,
        ),
        (
            "whoop_strain",
            round(float(cycle["strain"]), 1) if cycle.get("strain") is not None else None,
        ),
        ("whoop_calories", int(cycle["calories"]) if cycle.get("calories") is not None else None),
        ("whoop_steps", int(cycle["step_count"]) if cycle.get("step_count") is not None else None),
        ("whoop_workouts", workout_labels if workout_labels else None),
        ("whoop_score_state", primary_state),
    ]
    return {k: v for k, v in candidates if v is not None}


def _render_frontmatter_lines(properties: dict[str, Any]) -> list[str]:
    return [f"{k}: {_yaml_scalar(v)}" for k, v in properties.items()]


def _delta_suffix(
    value: float | None, baselines: dict[str, Any] | None, key: str, unit: str = ""
) -> str:
    if value is None or not baselines:
        return ""
    stats = baselines.get(key)
    if not isinstance(stats, dict) or stats.get("median") is None:
        return ""
    delta = value - float(stats["median"])
    sign = "+" if delta >= 0 else ""
    fmt_d = f"{delta:.1f}".rstrip("0").rstrip(".") if abs(delta) < 10 else f"{delta:.0f}"
    return f" ({sign}{fmt_d}{unit} vs 30d)"


def render_daily_note(
    summary: dict[str, Any],
    *,
    baselines: dict[str, Any] | None = None,
    style: str = "full",
    include_frontmatter: bool = True,
) -> dict[str, Any]:
    """Render a daily WHOOP summary dict into frontmatter properties + Markdown."""
    if style not in VALID_STYLES:
        raise ValueError(f"style must be one of {VALID_STYLES}, got {style!r}")

    date_str = str(summary.get("date") or "")
    cycle = summary.get("cycle")
    rec = summary.get("recovery")
    sleep = summary.get("sleep")
    naps = summary.get("naps") or []
    workouts = summary.get("workouts") or []
    has_data = bool(cycle or rec or sleep or naps or workouts)

    properties = _build_properties(summary)
    fm_lines = _render_frontmatter_lines(properties)
    frontmatter = (
        ("---\n" + "\n".join(fm_lines) + "\n---") if (include_frontmatter and fm_lines) else ""
    )

    rec_score = (
        float(rec["recovery_score"]) if rec and rec.get("recovery_score") is not None else None
    )
    zone = _readiness_zone(rec_score)
    zone_emoji = _ZONE_EMOJI.get(zone, "⚪") if zone else "⚪"
    hrv = float(rec["hrv_rmssd_ms"]) if rec and rec.get("hrv_rmssd_ms") is not None else None
    rhr = (
        float(rec["resting_heart_rate_bpm"])
        if rec and rec.get("resting_heart_rate_bpm") is not None
        else None
    )
    spo2 = float(rec["spo2_pct"]) if rec and rec.get("spo2_pct") is not None else None
    skin = float(rec["skin_temp_c"]) if rec and rec.get("skin_temp_c") is not None else None

    asleep_s = _asleep_seconds(sleep) if sleep else None
    in_bed_s = (
        float(sleep["in_bed_seconds"])
        if sleep and sleep.get("in_bed_seconds") is not None
        else None
    )
    deep_s = (
        float(sleep["deep_sleep_seconds"])
        if sleep and sleep.get("deep_sleep_seconds") is not None
        else None
    )
    rem_s = (
        float(sleep["rem_sleep_seconds"])
        if sleep and sleep.get("rem_sleep_seconds") is not None
        else None
    )
    bedtime = _fmt_hhmm(sleep.get("start_local") or sleep.get("start_utc")) if sleep else None
    waketime = _fmt_hhmm(sleep.get("end_local") or sleep.get("end_utc")) if sleep else None
    sleep_perf = (
        float(sleep["sleep_performance_pct"])
        if sleep and sleep.get("sleep_performance_pct") is not None
        else None
    )
    sleep_eff = (
        float(sleep["sleep_efficiency_pct"])
        if sleep and sleep.get("sleep_efficiency_pct") is not None
        else None
    )

    strain = float(cycle["strain"]) if cycle and cycle.get("strain") is not None else None
    calories = int(cycle["calories"]) if cycle and cycle.get("calories") is not None else None
    steps = int(cycle["step_count"]) if cycle and cycle.get("step_count") is not None else None

    if style == "compact":
        parts: list[str] = []
        if rec_score is not None:
            parts.append(f"{zone_emoji} Recovery **{round(rec_score)}%**")
        if hrv is not None:
            parts.append(f"HRV **{hrv:.1f} ms**")
        if rhr is not None:
            parts.append(f"RHR **{rhr:.0f} bpm**")
        if asleep_s is not None:
            parts.append(f"Sleep **{_fmt_duration(asleep_s)}**")
        if strain is not None:
            parts.append(f"Strain **{strain:.1f}**")
        if steps is not None:
            parts.append(f"Steps **{steps:,}**")
        line1 = " · ".join(parts) if parts else "No scored WHOOP metrics recorded yet."
        body_lines = [line1]
        if workouts:
            w_strs = [
                f"{w.get('sport_name') or 'Workout'}"
                + (f" ({float(w['strain']):.1f})" if w.get("strain") is not None else "")
                for w in workouts
            ]
            body_lines.append("Workouts: " + ", ".join(w_strs))
    else:
        bullets: list[str] = []
        if rec is not None:
            rec_parts: list[str] = []
            if rec_score is not None:
                rec_parts.append(
                    f"**{round(rec_score)}%**"
                    + _delta_suffix(rec_score, baselines, "recovery_score", "%")
                )
            elif rec.get("score_state"):
                rec_parts.append(f"`{rec['score_state']}`")
            if hrv is not None:
                rec_parts.append(
                    f"HRV {hrv:.1f} ms" + _delta_suffix(hrv, baselines, "hrv_rmssd_ms", " ms")
                )
            if rhr is not None:
                rec_parts.append(
                    f"RHR {rhr:.0f} bpm"
                    + _delta_suffix(rhr, baselines, "resting_heart_rate_bpm", " bpm")
                )
            if spo2 is not None:
                rec_parts.append(f"SpO2 {spo2:.1f}%")
            if skin is not None:
                rec_parts.append(f"Temp {skin:.2f}°C")
            bullets.append(f"- {zone_emoji} **Recovery:** " + " · ".join(rec_parts))

        if sleep is not None:
            s_parts: list[str] = []
            if asleep_s is not None:
                s_parts.append(f"**{_fmt_duration(asleep_s)}** asleep")
            elif in_bed_s is not None:
                s_parts.append(f"**{_fmt_duration(in_bed_s)}** in bed")
            elif sleep.get("score_state"):
                s_parts.append(f"`{sleep['score_state']}`")
            if bedtime and waketime:
                s_parts.append(f"{bedtime} → {waketime}")
            if sleep_perf is not None:
                s_parts.append(f"{sleep_perf:.0f}% perf")
            if sleep_eff is not None:
                s_parts.append(f"{sleep_eff:.0f}% eff")
            stage_bits = []
            if deep_s is not None:
                stage_bits.append(f"Deep {_fmt_duration(deep_s)}")
            if rem_s is not None:
                stage_bits.append(f"REM {_fmt_duration(rem_s)}")
            if stage_bits:
                s_parts.append(" / ".join(stage_bits))
            bullets.append("- **Sleep:** " + " · ".join(s_parts))

        if naps:
            nap_bits = []
            for n in naps:
                dur = _fmt_duration(n.get("in_bed_seconds"))
                st = _fmt_hhmm(n.get("start_local") or n.get("start_utc"))
                if st and dur:
                    nap_bits.append(f"{st} ({dur})")
                elif dur:
                    nap_bits.append(dur)
            if nap_bits:
                bullets.append("- **Naps:** " + ", ".join(nap_bits))

        if cycle is not None:
            c_parts: list[str] = []
            if strain is not None:
                c_parts.append(f"**{strain:.1f}**" + _delta_suffix(strain, baselines, "strain"))
            elif cycle.get("score_state"):
                c_parts.append(f"`{cycle['score_state']}`")
            if calories is not None:
                c_parts.append(f"{calories:,} kcal")
            if steps is not None:
                c_parts.append(f"{steps:,} steps")
            bullets.append("- **Day Strain:** " + " · ".join(c_parts))

        if workouts:
            w_lines: list[str] = []
            for w in workouts:
                name = (
                    str(w.get("sport_name") or f"sport_{w.get('sport_id', 'unknown')}")
                    .replace("_", " ")
                    .title()
                )
                bits = [name]
                w_st = _fmt_hhmm(w.get("start_local") or w.get("start_utc"))
                w_en = _fmt_hhmm(w.get("end_local") or w.get("end_utc"))
                if w_st and w_en:
                    bits.append(f"{w_st}-{w_en}")
                if w.get("strain") is not None:
                    bits.append(f"strain {float(w['strain']):.1f}")
                if w.get("avg_hr_bpm") is not None:
                    bits.append(f"avg {int(w['avg_hr_bpm'])} bpm")
                if w.get("calories") is not None:
                    bits.append(f"{int(w['calories'])} kcal")
                w_lines.append(" · ".join(bits))
            bullets.append("- **Workouts:** " + "; ".join(w_lines))

        if not bullets:
            bullets.append("- No WHOOP records cached for this date.")

        if style == "callout":
            title = f"> [!info] WHOOP — {date_str}"
            body_lines = [title] + [f"> {line}" for line in bullets]
        else:
            body_lines = [f"## WHOOP — {date_str}", "", *bullets]

    section = "\n".join([MARKER_START, *body_lines, MARKER_END])
    markdown = f"{frontmatter}\n\n{section}\n" if frontmatter else f"{section}\n"

    return {
        "date": date_str,
        "style": style,
        "has_data": has_data,
        "properties": properties,
        "frontmatter": frontmatter,
        "section": section,
        "markdown": markdown,
    }


def _strip_whoop_frontmatter_lines(fm_body: str) -> list[str]:
    """Remove existing top-level ``whoop_*`` keys (and any continuation lines).

    Preserves comments, ordering, and multiline values (such as ``tags:`` lists)
    belonging to every non-``whoop_*`` key.
    """
    kept: list[str] = []
    skipping_whoop = False
    for line in fm_body.splitlines():
        if line.startswith((" ", "\t")):
            if not skipping_whoop:
                kept.append(line)
            continue
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            skipping_whoop = False
            kept.append(line)
            continue
        key_match = re.match(r"^([A-Za-z0-9_-]+)\s*:", line)
        if key_match and key_match.group(1).startswith(WHOOP_PROP_PREFIX):
            skipping_whoop = True
            continue
        skipping_whoop = False
        kept.append(line)
    # Trim trailing blank lines inside the kept block to keep output tidy.
    while kept and kept[-1].strip() == "":
        kept.pop()
    return kept


def merge_into_note(
    existing_text: str | None,
    rendered: dict[str, Any],
    *,
    include_frontmatter: bool = True,
) -> str:
    """Surgically merge rendered WHOOP frontmatter and section into a Markdown note.

    Idempotent: calling again with identical data produces the exact same text.
    """
    if existing_text is None:
        return str(rendered["markdown"])

    properties: dict[str, Any] = rendered.get("properties") or {}
    fresh_fm_lines = _render_frontmatter_lines(properties)
    section = str(rendered["section"])

    fm_match = _FRONTMATTER_RE.match(existing_text)
    if fm_match:
        fm_body = fm_match.group(1)
        body = existing_text[fm_match.end() :]
        if include_frontmatter:
            kept_lines = _strip_whoop_frontmatter_lines(fm_body)
            merged_fm_lines = kept_lines + fresh_fm_lines
        else:
            merged_fm_lines = fm_body.splitlines()
        new_fm = "---\n" + "\n".join(merged_fm_lines) + "\n---\n" if merged_fm_lines else ""
    else:
        body = existing_text
        new_fm = (
            ("---\n" + "\n".join(fresh_fm_lines) + "\n---\n\n")
            if (include_frontmatter and fresh_fm_lines)
            else ""
        )

    s_idx = body.find(MARKER_START)
    e_idx = body.find(MARKER_END)
    if s_idx != -1 and e_idx != -1 and s_idx < e_idx:
        new_body = body[:s_idx] + section + body[e_idx + len(MARKER_END) :]
        if not new_body.endswith("\n"):
            new_body += "\n"
    else:
        trimmed = body.rstrip()
        if trimmed:
            # Preserve exact leading newline separation if frontmatter exists
            sep = "\n" if (new_fm.endswith("---\n") and not trimmed.startswith("\n")) else ""
            new_body = f"{sep}{trimmed}\n\n{section}\n"
        else:
            sep = "\n" if new_fm.endswith("---\n") else ""
            new_body = f"{sep}{section}\n"

    return new_fm + new_body


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".whoop_note.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_note_path(root: Path, template: str, d: datetime) -> Path:
    if Path(template).is_absolute():
        raise ValueError("filename_template must be a relative path")
    if not (
        "{date}" in template
        or ("{year}" in template and "{month}" in template and "{day}" in template)
    ):
        raise ValueError("filename_template must contain {date} or {year}, {month}, and {day}")
    try:
        rel = template.format(
            date=d.strftime("%Y-%m-%d"),
            year=d.strftime("%Y"),
            month=d.strftime("%m"),
            day=d.strftime("%d"),
        )
    except (KeyError, ValueError) as exc:
        raise ValueError(f"invalid filename_template: {exc}") from exc

    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("filename_template escapes notes_dir") from exc
    return candidate


def sync_notes_directory(
    store: WhoopStore,
    *,
    notes_dir: str,
    start: str | None = None,
    end: str | None = None,
    days: int = 7,
    filename_template: str = "{date}.md",
    style: str = "full",
    include_frontmatter: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Sync cached WHOOP summaries into Markdown daily notes under ``notes_dir``.

    Never raises — returns the standard error envelope on failure.
    """
    if not notes_dir or not str(notes_dir).strip():
        return _error("VALIDATION_ERROR", "notes_dir is required (or set WHOOP_NOTES_DIR)")
    if style not in VALID_STYLES:
        return _error("VALIDATION_ERROR", f"style must be one of {VALID_STYLES}, got {style!r}")

    try:
        if start is not None or end is not None:
            end_dt = _parse_date(end) if end else datetime.now(UTC)
            start_dt = _parse_date(start) if start else (end_dt - timedelta(days=days - 1))
        else:
            if not isinstance(days, int) or isinstance(days, bool) or not (1 <= days <= 365):
                return _error("VALIDATION_ERROR", "days must be an integer in [1, 365]")
            end_dt = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            start_dt = end_dt - timedelta(days=days - 1)
    except ValueError as exc:
        return _error("VALIDATION_ERROR", str(exc))

    if end_dt < start_dt:
        return _error("VALIDATION_ERROR", "end date must be >= start date")
    if (end_dt - start_dt).days > 365:
        return _error("VALIDATION_ERROR", "date range cannot exceed 366 days")

    root = Path(notes_dir).expanduser().resolve()
    try:
        # Validate template early before touching any files.
        _resolve_note_path(root, filename_template, start_dt)
    except ValueError as exc:
        return _error("VALIDATION_ERROR", str(exc))

    try:
        total_cached = sum(store.count(t) for t in RECORD_TABLES)
        if total_cached == 0:
            return _error(
                "CACHE_EMPTY",
                "no cached WHOOP records found; run sync_whoop() first",
            )

        baselines = compute_trends(store, days=30, end_date=end_dt.strftime("%Y-%m-%d"))[
            "baselines"
        ]

        counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped_empty": 0}
        files_out: list[dict[str, str]] = []

        cursor = start_dt
        while cursor <= end_dt:
            date_str = cursor.strftime("%Y-%m-%d")
            summary = _assemble_day_from_store(store, date_str)
            rendered = render_daily_note(
                summary,
                baselines=baselines,
                style=style,
                include_frontmatter=include_frontmatter,
            )
            if not rendered["has_data"]:
                counts["skipped_empty"] += 1
                cursor += timedelta(days=1)
                continue

            note_path = _resolve_note_path(root, filename_template, cursor)
            if note_path.exists():
                existing = note_path.read_text(encoding="utf-8")
                merged = merge_into_note(
                    existing, rendered, include_frontmatter=include_frontmatter
                )
                action = "unchanged" if merged == existing else "updated"
            else:
                merged = merge_into_note(None, rendered, include_frontmatter=include_frontmatter)
                action = "created"

            if action in ("created", "updated") and not dry_run:
                _atomic_write_text(note_path, merged)

            counts[action] += 1
            files_out.append({"date": date_str, "path": str(note_path), "action": action})
            cursor += timedelta(days=1)

        return {
            "status": "success",
            "notes_dir": str(root),
            "dry_run": dry_run,
            "range": {"start": start_dt.strftime("%Y-%m-%d"), "end": end_dt.strftime("%Y-%m-%d")},
            "counts": counts,
            "files": files_out,
        }
    except Exception as exc:
        return _error("EXPORT_ERROR", f"{type(exc).__name__}: {exc}")


def main(argv: list[str] | None = None) -> int:
    """Console-script entry point registered as ``whoop-mcp-sync-notes``."""
    parser = argparse.ArgumentParser(
        prog="whoop-mcp-sync-notes",
        description=(
            "Sync cached WHOOP daily summaries into Markdown/Obsidian daily notes "
            "using idempotent YAML frontmatter properties and marker blocks."
        ),
    )
    parser.add_argument(
        "--dir",
        dest="notes_dir",
        default=os.getenv("WHOOP_NOTES_DIR", ""),
        help="Target notes/vault directory (defaults to $WHOOP_NOTES_DIR).",
    )
    parser.add_argument("--days", type=int, default=7, help="Trailing days to sync (default: 7).")
    parser.add_argument("--start", default=None, help="Explicit start date YYYY-MM-DD.")
    parser.add_argument("--end", default=None, help="Explicit end date YYYY-MM-DD.")
    parser.add_argument(
        "--template",
        default="{date}.md",
        help="Relative filename template (default: '{date}.md').",
    )
    parser.add_argument(
        "--style",
        choices=VALID_STYLES,
        default="full",
        help="Markdown block style (default: full).",
    )
    parser.add_argument(
        "--no-frontmatter",
        action="store_true",
        help="Skip merging whoop_* YAML frontmatter properties.",
    )
    parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Skip refreshing the local cache from the WHOOP API first.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute actions without writing any files.",
    )
    args = parser.parse_args(argv)

    if not args.notes_dir:
        print("ERROR: pass --dir <path> or set WHOOP_NOTES_DIR.", file=sys.stderr)
        return 1

    db_path = os.getenv("WHOOP_DB_PATH") or os.path.join(
        os.path.expanduser("~"), ".whoop-mcp-server", "whoop.db"
    )
    store = WhoopStore(db_path)
    store.init_schema()
    try:
        if not args.no_sync:
            from whoop_client import WhoopClient
            from whoop_sync import run_sync

            sync_res = asyncio.run(run_sync(store=store, client=WhoopClient()))
            if sync_res.get("status") == "error":
                warnings = "; ".join(sync_res.get("warnings") or [])
                print(f"ERROR: WHOOP API sync failed ({warnings}).", file=sys.stderr)
                return 1

        res = sync_notes_directory(
            store,
            notes_dir=args.notes_dir,
            start=args.start,
            end=args.end,
            days=args.days,
            filename_template=args.template,
            style=args.style,
            include_frontmatter=not args.no_frontmatter,
            dry_run=args.dry_run,
        )
        if "error" in res:
            err = res["error"]
            print(f"ERROR [{err['code']}]: {err['message']}", file=sys.stderr)
            return 1

        c = res["counts"]
        prefix = "[dry-run] " if args.dry_run else ""
        print(
            f"{prefix}Synced WHOOP notes ({res['range']['start']}..{res['range']['end']}) "
            f"into {res['notes_dir']}: "
            f"{c['created']} created, {c['updated']} updated, "
            f"{c['unchanged']} unchanged, {c['skipped_empty']} skipped."
        )
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
