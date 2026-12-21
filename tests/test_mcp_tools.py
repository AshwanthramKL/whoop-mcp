"""
Tests for the M1 MCP tool layer.

We patch the underlying WhoopClient to isolate the tool functions from HTTP,
then verify (a) error wrapping, (b) tools never raise, (c) FastMCP schema
generation shows the expected params for two representative tools.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

import whoop_mcp_server as server
from whoop_client import (
    AuthError,
    NotFoundError,
    RateLimitError,
    UpstreamError,
    ValidationError,
)

# ----- helpers -----


@pytest.fixture
def stub_client(monkeypatch):
    """Replace the module-level client with a MagicMock that has async methods."""
    fake = MagicMock()
    # All list_* / get_* methods are async
    for name in [
        "get_profile",
        "get_body_measurement",
        "list_cycles",
        "get_cycle",
        "get_cycle_sleep",
        "get_cycle_recovery",
        "list_recoveries",
        "list_sleeps",
        "get_sleep",
        "list_workouts",
        "get_workout",
    ]:
        setattr(fake, name, AsyncMock())
    fake.get_auth_status = MagicMock(return_value={"status": "valid"})

    monkeypatch.setattr(server, "_get_client", lambda: fake)
    return fake


# ----- happy path + error wrapping -----


@pytest.mark.asyncio
async def test_get_whoop_profile_happy(stub_client):
    stub_client.get_profile.return_value = {
        "email": "x@y.z",
        "first_name": "Ash",
        "last_name": "K",
        "user_id": "<REDACTED>",
    }
    out = await server.get_whoop_profile()
    # M2: user_id stripped, rest flattened through
    assert "user_id" not in out
    assert out["email"] == "x@y.z"
    assert out["first_name"] == "Ash"


@pytest.mark.asyncio
async def test_get_whoop_cycle_flatten(stub_client, fixture_loader):
    stub_client.get_cycle.return_value = fixture_loader("cycle_single")
    out = await server.get_whoop_cycle(cycle_id=1446265073)
    assert out["id"] == 1446265073
    assert "user_id" not in out
    assert "score" not in out  # lifted up
    assert out["score_state"] == "SCORED"
    assert out["avg_hr_bpm"] == 67
    assert "calories" in out


@pytest.mark.asyncio
async def test_list_whoop_cycles_records_are_flattened(stub_client, fixture_loader):
    page = fixture_loader("cycles_page")
    stub_client.list_cycles.return_value = page["records"]
    out = await server.list_whoop_cycles()
    assert "records" in out
    first = out["records"][0]
    assert "user_id" not in first
    assert "score" not in first
    assert "avg_hr_bpm" in first


@pytest.mark.asyncio
async def test_list_whoop_recoveries_flattened(stub_client, fixture_loader):
    page = fixture_loader("recoveries_page")
    stub_client.list_recoveries.return_value = page["records"]
    out = await server.list_whoop_recoveries()
    first = out["records"][0]
    assert "user_id" not in first
    assert "score" not in first
    assert "hrv_rmssd_ms" in first
    assert "resting_heart_rate_bpm" in first


@pytest.mark.asyncio
async def test_list_whoop_sleeps_flattened(stub_client, fixture_loader):
    page = fixture_loader("sleeps_page")
    stub_client.list_sleeps.return_value = page["records"]
    out = await server.list_whoop_sleeps()
    first = out["records"][0]
    assert "score" not in first
    assert "in_bed_seconds" in first
    assert "deep_sleep_seconds" in first


@pytest.mark.asyncio
async def test_list_whoop_workouts_flattened(stub_client, fixture_loader):
    page = fixture_loader("workouts_page")
    stub_client.list_workouts.return_value = page["records"]
    out = await server.list_whoop_workouts()
    first = out["records"][0]
    assert "user_id" not in first
    assert "score" not in first
    assert "calories" in first


@pytest.mark.asyncio
async def test_tool_auth_failed_error_mapping(stub_client):
    stub_client.get_profile.side_effect = AuthError(
        "AUTH_FAILED", 401, "bad token", "/user/profile/basic"
    )
    out = await server.get_whoop_profile()
    assert out["error"]["code"] == "AUTH_FAILED"
    assert "endpoint" in out["error"]


@pytest.mark.asyncio
async def test_tool_rate_limited_error_mapping(stub_client):
    stub_client.list_cycles.side_effect = RateLimitError("RATE_LIMITED", 429, "slow", "/cycle")
    out = await server.list_whoop_cycles()
    assert out["error"]["code"] == "RATE_LIMITED"


@pytest.mark.asyncio
async def test_tool_not_found_error_mapping(stub_client):
    stub_client.get_cycle.side_effect = NotFoundError("NOT_FOUND", 404, "no", "/cycle/1")
    out = await server.get_whoop_cycle(cycle_id=1)
    assert out["error"]["code"] == "NOT_FOUND"


@pytest.mark.asyncio
async def test_tool_upstream_error_mapping(stub_client):
    stub_client.list_workouts.side_effect = UpstreamError(
        "UPSTREAM_ERROR", 503, "down", "/activity/workout"
    )
    out = await server.list_whoop_workouts()
    assert out["error"]["code"] == "UPSTREAM_ERROR"


@pytest.mark.asyncio
async def test_tool_validation_error_mapping(stub_client):
    stub_client.list_sleeps.side_effect = ValidationError(
        "VALIDATION_ERROR", 0, "bad date", "/activity/sleep"
    )
    out = await server.list_whoop_sleeps(start="not-a-date")
    assert out["error"]["code"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_tool_unexpected_exception_maps_to_upstream(stub_client):
    stub_client.get_body_measurement.side_effect = RuntimeError("boom")
    out = await server.get_whoop_body_measurement()
    assert out["error"]["code"] == "UPSTREAM_ERROR"
    # Must not leak a traceback, only the message string
    assert "Traceback" not in out["error"]["message"]


@pytest.mark.asyncio
async def test_all_list_tools_never_raise(stub_client):
    for tool, method in [
        (server.list_whoop_cycles, "list_cycles"),
        (server.list_whoop_recoveries, "list_recoveries"),
        (server.list_whoop_sleeps, "list_sleeps"),
        (server.list_whoop_workouts, "list_workouts"),
    ]:
        getattr(stub_client, method).side_effect = RuntimeError("boom")
        out = await tool()
        assert "error" in out


# ----- MCP v2 schema, annotations, new tools & prompts checks -----


async def _list_tools_map() -> dict:
    tools = await server.mcp.list_tools()
    return {t.name: t for t in tools}


async def _tool_schema(tool_name: str) -> dict:
    """Pull the MCP v2 input schema for a registered tool."""
    tools = await _list_tools_map()
    return tools[tool_name].input_schema


@pytest.mark.asyncio
async def test_list_cycles_schema_has_start_end_limit():
    schema = await _tool_schema("list_whoop_cycles")
    props = schema.get("properties", {})
    assert "start" in props
    assert "end" in props
    assert "limit" in props
    # These should all be optional, so nothing in required
    required = schema.get("required", []) or []
    assert "start" not in required
    assert "end" not in required
    assert "limit" not in required


@pytest.mark.asyncio
async def test_get_cycle_schema_requires_cycle_id():
    schema = await _tool_schema("get_whoop_cycle")
    props = schema.get("properties", {})
    assert "cycle_id" in props
    required = schema.get("required", []) or []
    assert "cycle_id" in required


@pytest.mark.asyncio
async def test_expected_tools_registered_with_annotations():
    read_tools = {
        "get_whoop_auth_status",
        "get_whoop_profile",
        "get_whoop_body_measurement",
        "list_whoop_cycles",
        "get_whoop_cycle",
        "get_whoop_cycle_sleep",
        "get_whoop_cycle_recovery",
        "list_whoop_recoveries",
        "list_whoop_sleeps",
        "get_whoop_sleep",
        "list_whoop_workouts",
        "get_whoop_workout",
        "get_whoop_daily_summary",
        "get_whoop_events",
        "health_check",
        "get_whoop_trends",
        "get_whoop_today",
        "render_whoop_note",
    }
    write_tools = {
        "sync_whoop",
        "export_whoop",
        "sync_whoop_notes",
    }
    expected = read_tools | write_tools
    tools = await _list_tools_map()
    assert set(tools.keys()) == expected

    for name in read_tools:
        ann = tools[name].annotations
        assert ann is not None, f"missing annotations on {name}"
        assert ann.read_only_hint is True, f"{name} should be read_only_hint=True"
        assert ann.destructive_hint is False

    for name in write_tools:
        ann = tools[name].annotations
        assert ann is not None, f"missing annotations on {name}"
        assert ann.read_only_hint is False, f"{name} should be read_only_hint=False"
        assert ann.destructive_hint is False


@pytest.mark.asyncio
async def test_analytics_and_notes_tools_end_to_end(tmp_path):
    from whoop_models import Cycle, Recovery

    store = server._get_store()
    c_raw = {
        "id": 99,
        "start": "2026-12-20T01:30:00Z",
        "end": "2026-12-20T18:00:00Z",
        "timezone_offset": "+05:30",
        "updated_at": "2026-12-20T18:05:00Z",
        "score_state": "SCORED",
        "step_count": 10000,
        "score": {
            "strain": 11.0,
            "kilojoule": 7500.0,
            "average_heart_rate": 66,
            "max_heart_rate": 150,
        },
    }
    r_raw = {
        "cycle_id": 99,
        "sleep_id": "s99",
        "updated_at": "2026-12-20T02:00:00Z",
        "score_state": "SCORED",
        "score": {
            "recovery_score": 81.0,
            "resting_heart_rate": 53.0,
            "hrv_rmssd_milli": 64.0,
            "spo2_percentage": 97.5,
            "skin_temp_celsius": 33.9,
            "user_calibrating": False,
        },
    }
    store.upsert_records("cycles", [(c_raw, Cycle.model_validate(c_raw).flatten())])
    store.upsert_records("recoveries", [(r_raw, Recovery.model_validate(r_raw).flatten())])

    trends = await server.get_whoop_trends(days=30, end_date="2026-12-20")
    assert trends["baselines"]["step_count"]["median"] == 10000

    bad_trends = await server.get_whoop_trends(days=2)
    assert bad_trends["error"]["code"] == "VALIDATION_ERROR"

    today = await server.get_whoop_today(fresh=False)
    assert today["date"] == "2026-12-20"
    assert today["readiness_zone"] == "green"

    note = await server.render_whoop_note(date="2026-12-20", style="compact")
    assert note["properties"]["whoop_recovery"] == 81
    assert "whoop-mcp:start" in note["markdown"]

    missing_dir = await server.sync_whoop_notes(notes_dir="", sync_api_first=False)
    assert missing_dir["error"]["code"] == "VALIDATION_ERROR"

    vault = tmp_path / "vault"
    sync_res = await server.sync_whoop_notes(
        notes_dir=str(vault),
        start="2026-12-20",
        end="2026-12-20",
        sync_api_first=False,
    )
    assert sync_res["status"] == "success"
    assert sync_res["counts"]["created"] == 1
    assert (vault / "2026-12-20.md").is_file()


@pytest.mark.asyncio
async def test_prompts_registered_and_render():
    prompts = await server.mcp.list_prompts()
    names = {p.name for p in prompts}
    assert names == {
        "whoop_morning_briefing",
        "whoop_weekly_review",
        "whoop_daily_note",
        "whoop_training_load",
    }
    res = await server.mcp.get_prompt("whoop_weekly_review", {"days": 14})
    assert "14" in res.messages[0].content.text
    note_prompt = await server.mcp.get_prompt("whoop_daily_note", {"date": "2026-12-20"})
    assert "2026-12-20" in note_prompt.messages[0].content.text
