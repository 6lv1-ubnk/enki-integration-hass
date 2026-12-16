"""Tests for writing thermostat setpoints through heating policies."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from aioresponses import aioresponses
from enki.api.client import EnkiAPI
from enki.api.gateway_registry import WIRED_PATH_PREFIXES
from enki.exceptions import EnkiConnectionError
from enki.lib.command_override import THERMOSTAT_SETPOINT_CAPABILITY

ENKI_BASE = "https://enki.api.devportal.adeo.cloud"


def _api(policy_type: str) -> tuple[EnkiAPI, MagicMock]:
    api = EnkiAPI("user@example.com", "secret")
    http = MagicMock()
    http.get_current_policy = AsyncMock(return_value={"type": policy_type})
    http.post_policy = AsyncMock()
    http.create_thermostat_setpoint_override = AsyncMock()
    http.get_override_info = AsyncMock(return_value={})
    api._get_http = AsyncMock(return_value=http)  # type: ignore[method-assign]
    api.async_set_capability_value = AsyncMock()
    return api, http


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_type", ["MANUAL", "FROST_PROTECTION", "OFF"])
async def test_protective_or_manual_policy_writes_a_manual_setpoint(
    policy_type: str,
) -> None:
    api, http = _api(policy_type)

    applied = await api.async_set_thermostat_target_temperature("home-1", "node-1", 19.5)

    assert applied is True
    http.post_policy.assert_awaited_once_with(
        "home-1",
        "node-1",
        THERMOSTAT_SETPOINT_CAPABILITY,
        19.5,
        policy_type="MANUAL",
    )
    http.create_thermostat_setpoint_override.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_type", ["FROST_PROTECTION", "OFF"])
async def test_setpoint_at_the_floor_keeps_the_protective_policy(policy_type: str) -> None:
    """The guard also lives here: at start-up the entity does not know the policy."""
    api, http = _api(policy_type)

    applied = await api.async_set_thermostat_target_temperature(
        "home-1", "node-1", 7.0, floor=7.0
    )

    assert applied is False
    http.post_policy.assert_not_awaited()
    http.create_thermostat_setpoint_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_setpoint_above_the_floor_leaves_the_protective_policy() -> None:
    api, http = _api("FROST_PROTECTION")

    applied = await api.async_set_thermostat_target_temperature(
        "home-1", "node-1", 16.5, floor=7.0
    )

    assert applied is True
    http.post_policy.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_type", ["INDIVIDUAL_SCHEDULE", "COLLECTIVE_SCHEDULE"])
async def test_schedule_policy_uses_the_command_override(policy_type: str) -> None:
    api, http = _api(policy_type)

    applied = await api.async_set_thermostat_target_temperature("home-1", "node-1", 19.5)

    assert applied is True
    http.post_policy.assert_not_awaited()
    call = http.create_thermostat_setpoint_override.await_args
    assert call.args == ("home-1", "node-1", 19.5)
    end_time = call.kwargs["end_time"]
    assert isinstance(end_time, str) and end_time.endswith("Z")
    assert api._thermostat_override_cache["node-1"][1] == {
        "value": 19.5,
        "endTime": end_time,
    }


@pytest.mark.asyncio
async def test_schedule_reuses_the_active_override_end_time() -> None:
    api, http = _api("INDIVIDUAL_SCHEDULE")
    http.get_override_info.return_value = {
        "additionalFeatures": {
            "commandOverride": {"current": {"value": 19.5, "endTime": "2099-01-01T00:00:00Z"}}
        }
    }

    await api.async_set_thermostat_target_temperature("home-1", "node-1", 20.0)

    assert http.create_thermostat_setpoint_override.await_args.kwargs["end_time"] == (
        "2099-01-01T00:00:00Z"
    )


@pytest.mark.asyncio
async def test_schedule_ignores_a_past_override_end_time() -> None:
    api, http = _api("INDIVIDUAL_SCHEDULE")
    http.get_override_info.return_value = {
        "additionalFeatures": {
            "commandOverride": {"current": {"value": 19.5, "endTime": "2020-01-01T00:00:00Z"}}
        }
    }

    await api.async_set_thermostat_target_temperature("home-1", "node-1", 20.0)

    end_time = http.create_thermostat_setpoint_override.await_args.kwargs["end_time"]
    assert isinstance(end_time, str)
    assert end_time != "2020-01-01T00:00:00Z"
    assert api._thermostat_override_cache["node-1"][1]["endTime"] == end_time


@pytest.mark.asyncio
async def test_the_derogation_length_comes_from_the_options() -> None:
    api, http = _api("INDIVIDUAL_SCHEDULE")
    api._derogation_hours = 3

    await api.async_set_thermostat_target_temperature("home-1", "node-1", 19.5)

    end_time = http.create_thermostat_setpoint_override.await_args.kwargs["end_time"]
    delta = datetime.fromisoformat(end_time.replace("Z", "+00:00")) - datetime.now(UTC)
    assert timedelta(hours=2, minutes=55) < delta < timedelta(hours=3, minutes=5)


@pytest.mark.asyncio
async def test_the_policy_ttl_comes_from_the_options() -> None:
    api, http = _api("MANUAL")
    api._policy_ttl = 0

    await api.async_get_heating_policy("home-1", "node-1")
    await api.async_get_heating_policy("home-1", "node-1")

    assert http.get_current_policy.await_count == 2


@pytest.mark.asyncio
async def test_manual_policy_falls_back_to_derogation_when_policy_route_fails() -> None:
    api, http = _api("MANUAL")
    http.post_policy.side_effect = EnkiConnectionError("unsupported", status=404)

    applied = await api.async_set_thermostat_target_temperature("home-1", "node-1", 19.5)

    assert applied is True
    http.create_thermostat_setpoint_override.assert_awaited_once()


@pytest.mark.asyncio
async def test_frost_policy_does_not_create_a_ghost_override() -> None:
    api, http = _api("FROST_PROTECTION")
    http.post_policy.side_effect = EnkiConnectionError("unsupported", status=404)

    applied = await api.async_set_thermostat_target_temperature("home-1", "node-1", 19.5)

    assert applied is False
    http.create_thermostat_setpoint_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_off_policy_does_not_create_a_ghost_override() -> None:
    api, http = _api("OFF")
    http.post_policy.side_effect = EnkiConnectionError("unsupported", status=404)

    applied = await api.async_set_thermostat_target_temperature("home-1", "node-1", 19.5)

    assert applied is False
    http.create_thermostat_setpoint_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_unexpected_policy_failure_is_raised() -> None:
    api, http = _api("MANUAL")
    http.post_policy.side_effect = EnkiConnectionError("upstream", status=500)

    with pytest.raises(EnkiConnectionError):
        await api.async_set_thermostat_target_temperature("home-1", "node-1", 19.5)

    http.create_thermostat_setpoint_override.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_thermostat_policy_returns_false_on_404() -> None:
    api, http = _api("MANUAL")
    http.post_policy.side_effect = EnkiConnectionError("unsupported", status=404)

    assert await api.async_set_thermostat_policy("home-1", "node-1", "OFF") is False
    assert "node-1" not in api._heating_policy_cache


@pytest.mark.asyncio
async def test_set_thermostat_policy_updates_the_cache() -> None:
    api, http = _api("MANUAL")

    assert await api.async_set_thermostat_policy("home-1", "node-1", "OFF") is True
    assert api._heating_policy_cache["node-1"][1] == {"type": "OFF"}


@pytest.mark.asyncio
async def test_set_thermostat_policy_forgets_the_cached_override() -> None:
    """MANUAL drops the active override, and the response does not say so."""
    api, http = _api("MANUAL")
    api._thermostat_override_cache["node-1"] = (0.0, {"id": "o-1", "value": 16.5})

    assert await api.async_set_thermostat_policy("home-1", "node-1", "MANUAL") is True
    assert "node-1" not in api._thermostat_override_cache


@pytest.mark.asyncio
async def test_get_thermostat_override_parses_the_current_entry() -> None:
    api, http = _api("MANUAL")
    http.get_override_info.return_value = {
        "additionalFeatures": {
            "commandOverride": {"current": {"id": "o-1", "value": 19.5, "endTime": "x"}}
        }
    }

    assert await api.async_get_thermostat_override("home-1", "node-1") == {
        "id": "o-1",
        "value": 19.5,
        "endTime": "x",
    }


@pytest.mark.asyncio
async def test_transport_post_policy_sends_a_bare_type() -> None:
    api = EnkiAPI("user@example.com", "secret")
    api._auth.connect = AsyncMock()
    api._auth.ensure_valid = AsyncMock()
    api._auth.auth_headers = MagicMock(side_effect=lambda extra: extra)

    prefix = WIRED_PATH_PREFIXES["heating_controller"]
    url = f"{ENKI_BASE}{prefix}/nodes/node-1/policies"

    with aioresponses() as mocked:
        mocked.post(re.compile(re.escape(url) + r"(\?.*)?$"), status=204)
        http = await api._get_http()
        await http.post_policy("home-1", "node-1", None, policy_type="OFF")

    assert mocked.requests
    call = next(iter(mocked.requests.values()))[-1]
    assert call.kwargs["json"] == {"type": "OFF"}
    assert call.kwargs["params"] == {"homeId": "home-1"}
    await api.async_close()


@pytest.mark.asyncio
async def test_transport_post_policy_keeps_the_water_heater_payload() -> None:
    api = EnkiAPI("user@example.com", "secret")
    api._auth.connect = AsyncMock()
    api._auth.ensure_valid = AsyncMock()
    api._auth.auth_headers = MagicMock(side_effect=lambda extra: extra)

    prefix = WIRED_PATH_PREFIXES["heating_controller"]
    url = f"{ENKI_BASE}{prefix}/nodes/node-1/policies"

    with aioresponses() as mocked:
        mocked.post(re.compile(re.escape(url) + r"(\?.*)?$"), status=204)
        http = await api._get_http()
        await http.post_policy("home-1", "node-1", "change_water_heater_mode", "CLEAN")

    assert mocked.requests
    call = next(iter(mocked.requests.values()))[-1]
    assert call.kwargs["json"] == {
        "capabilityId": "change_water_heater_mode",
        "value": "CLEAN",
    }
    assert call.kwargs["params"] == {"homeId": "home-1"}
    await api.async_close()
