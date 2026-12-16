"""Unit tests for the thermostat climate entity."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, call

import pytest
from enki.climate import EnkiThermostatClimate
from enki.domain.models import EnkiDevice
from homeassistant.components.climate.const import (
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE
from homeassistant.exceptions import HomeAssistantError


def _device(**kwargs) -> EnkiDevice:
    defaults = {
        "home_id": "home-1",
        "device_id": "dev-1",
        "node_id": "node-1",
        "device_name": "Radiator",
        "device_type": "heaters_and_pilot_wires",
        "is_enabled": True,
        "state": "ACTIVE",
        "capabilities": ["change_thermostat_target_temperature"],
    }
    defaults.update(kwargs)
    return EnkiDevice(**defaults)


def _entity(reported: dict) -> EnkiThermostatClimate:
    device = _device(last_reported_value=reported)
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.get_device_by_node = lambda node_id: device
    coordinator.update_cached_value = MagicMock()
    coordinator.api.async_set_thermostat_target_temperature = AsyncMock(return_value=True)
    coordinator.api.async_set_thermostat_policy = AsyncMock(return_value=True)
    return EnkiThermostatClimate(coordinator, device)


def test_reports_current_and_target_temperature() -> None:
    e = _entity({"current_temperature": 20.5, "thermostat_target_temperature": 21.0})
    assert e.native_current_temperature == 20.5
    assert e.native_target_temperature == 21.0


def test_hvac_mode_off_at_frost_setpoint() -> None:
    # default range min is 7 °C → target at/below that is "off".
    assert _entity({"thermostat_target_temperature": 7.0}).hvac_mode == HVACMode.OFF
    assert _entity({"thermostat_target_temperature": 20.0}).hvac_mode == HVACMode.HEAT


def test_hvac_mode_from_policy_off() -> None:
    assert (
        _entity({"heating_policy": "OFF", "thermostat_target_temperature": 21.0}).hvac_mode
        == HVACMode.OFF
    )


def test_hvac_mode_from_policy_frost_is_heat() -> None:
    assert (
        _entity(
            {"heating_policy": "FROST_PROTECTION", "thermostat_target_temperature": 7.0}
        ).hvac_mode
        == HVACMode.HEAT
    )


def test_hvac_mode_from_policy_manual_at_minimum_is_heat() -> None:
    assert (
        _entity({"heating_policy": "MANUAL", "thermostat_target_temperature": 7.0}).hvac_mode
        == HVACMode.HEAT
    )


@pytest.mark.parametrize("policy", ["INDIVIDUAL_SCHEDULE", "COLLECTIVE_SCHEDULE"])
def test_hvac_mode_from_schedule_policy_is_heat(policy: str) -> None:
    assert (
        _entity({"heating_policy": policy, "thermostat_target_temperature": 7.0}).hvac_mode
        == HVACMode.HEAT
    )


def test_preset_modes_are_exposed_only_with_a_policy() -> None:
    assert _entity({"heating_policy": "MANUAL"}).preset_modes == [
        "schedule",
        "manual",
        "frost",
    ]
    assert _entity({}).preset_modes is None


def test_supported_features_gate_the_preset_mode() -> None:
    assert (
        _entity({"heating_policy": "MANUAL"}).supported_features & ClimateEntityFeature.PRESET_MODE
    )
    assert not (_entity({}).supported_features & ClimateEntityFeature.PRESET_MODE)


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        ("MANUAL", "manual"),
        ("FROST_PROTECTION", "frost"),
        ("OFF", None),
        ("INDIVIDUAL_SCHEDULE", "schedule"),
        ("COLLECTIVE_SCHEDULE", "schedule"),
    ],
)
def test_preset_mode_maps_the_policy(policy: str, expected: str | None) -> None:
    assert _entity({"heating_policy": policy}).preset_mode == expected


@pytest.mark.asyncio
async def test_set_preset_schedule_is_refused_without_touching_the_cloud() -> None:
    """The policy route answers 400 for a bare INDIVIDUAL_SCHEDULE (probed)."""
    e = _entity({"heating_policy": "MANUAL"})

    with pytest.raises(HomeAssistantError):
        await e.async_set_preset_mode("schedule")

    e.coordinator.api.async_set_thermostat_policy.assert_not_awaited()
    e.coordinator.update_cached_value.assert_not_called()


@pytest.mark.asyncio
async def test_set_preset_frost_writes_the_frost_policy_and_pins_the_setpoint() -> None:
    e = _entity({"heating_policy": "MANUAL", "thermostat_target_temperature": 19.0})

    await e.async_set_preset_mode("frost")

    e.coordinator.api.async_set_thermostat_policy.assert_awaited_once_with(
        "home-1", "node-1", "FROST_PROTECTION"
    )
    assert e.coordinator.update_cached_value.call_args_list == [
        call("node-1", "heating_policy", "FROST_PROTECTION"),
        call("node-1", "thermostat_target_temperature", 7.0),
    ]
    e.coordinator.async_request_refresh.assert_called_once()


@pytest.mark.asyncio
async def test_set_preset_manual_restores_the_setpoint_frost_took_away() -> None:
    """The cloud restores the last manual setpoint; nothing exposes it meanwhile."""
    e = _entity({"heating_policy": "MANUAL", "thermostat_target_temperature": 19.0})
    await e.async_set_preset_mode("frost")

    e._device.last_reported_value["heating_policy"] = "FROST_PROTECTION"
    e._device.last_reported_value["thermostat_target_temperature"] = 7.0
    e.coordinator.update_cached_value.reset_mock()

    await e.async_set_preset_mode("manual")

    assert e.coordinator.update_cached_value.call_args_list == [
        call("node-1", "heating_policy", "MANUAL"),
        call("node-1", "thermostat_target_temperature", 19.0),
    ]


@pytest.mark.asyncio
async def test_set_preset_manual_without_a_remembered_setpoint_only_writes_the_policy() -> None:
    e = _entity({"heating_policy": "FROST_PROTECTION"})

    await e.async_set_preset_mode("manual")

    e.coordinator.api.async_set_thermostat_policy.assert_awaited_once_with(
        "home-1", "node-1", "MANUAL"
    )
    e.coordinator.update_cached_value.assert_called_once_with("node-1", "heating_policy", "MANUAL")


@pytest.mark.asyncio
async def test_set_preset_manual_does_not_remember_the_range_minimum() -> None:
    """The card can show the frost pin under MANUAL; that is not a setpoint.

    Seen on a BE_ELHE_1: a manual press while the radiator was OFF predicted
    7 °C, the range minimum a frost policy pins, and the card stayed there until
    the next poll put the restored 16.5 back.
    """
    e = _entity({"heating_policy": "MANUAL", "thermostat_target_temperature": 7.0})
    assert e._attr_min_temp == 7.0

    await e.async_set_preset_mode("manual")
    e._device.last_reported_value["heating_policy"] = "OFF"
    e._device.last_reported_value["thermostat_target_temperature"] = 16.5
    e.coordinator.update_cached_value.reset_mock()

    await e.async_set_preset_mode("manual")

    e.coordinator.update_cached_value.assert_called_once_with("node-1", "heating_policy", "MANUAL")


def test_extra_state_attributes_reports_the_raw_policy() -> None:
    assert _entity({"heating_policy": "COLLECTIVE_SCHEDULE"}).extra_state_attributes == {
        "heating_policy": "COLLECTIVE_SCHEDULE"
    }
    assert _entity({}).extra_state_attributes == {}


def test_hvac_action_maps_running_state() -> None:
    assert _entity({"thermostat_running_state": "HEAT"}).hvac_action == HVACAction.HEATING
    assert _entity({"thermostat_running_state": "IDLE"}).hvac_action == HVACAction.IDLE
    assert _entity({}).hvac_action is None


@pytest.mark.asyncio
async def test_set_temperature_posts_and_caches() -> None:
    e = _entity({})
    await e.async_set_temperature(**{ATTR_TEMPERATURE: 19.5})
    e.coordinator.api.async_set_thermostat_target_temperature.assert_awaited_once_with(
        "home-1", "node-1", 19.5, floor=7.0
    )
    e.coordinator.update_cached_value.assert_called_once_with(
        "node-1", "thermostat_target_temperature", 19.5
    )


@pytest.mark.asyncio
async def test_set_temperature_at_the_frost_pin_keeps_the_protective_policy() -> None:
    """VTherm resends its target 2 s after hvac_mode heat.

    On a radiator the bridge had just switched to FROST_PROTECTION, that resend
    carried the range minimum (7 °C) and dropped the policy back to MANUAL.
    Writing the frost pin is not a request to heat.
    """
    e = _entity({"heating_policy": "FROST_PROTECTION", "thermostat_target_temperature": 7.0})

    await e.async_set_temperature(**{ATTR_TEMPERATURE: 7.0})

    e.coordinator.api.async_set_thermostat_target_temperature.assert_not_awaited()
    e.coordinator.update_cached_value.assert_not_called()


@pytest.mark.asyncio
async def test_set_temperature_above_the_frost_pin_leaves_the_policy() -> None:
    e = _entity({"heating_policy": "FROST_PROTECTION", "thermostat_target_temperature": 7.0})

    await e.async_set_temperature(**{ATTR_TEMPERATURE: 16.5})

    e.coordinator.api.async_set_thermostat_target_temperature.assert_awaited_once_with(
        "home-1", "node-1", 16.5, floor=7.0
    )
    e.coordinator.update_cached_value.assert_any_call("node-1", "heating_policy", "MANUAL")


@pytest.mark.asyncio
async def test_set_temperature_ignored_without_value() -> None:
    e = _entity({})
    await e.async_set_temperature()
    e.coordinator.api.async_set_thermostat_target_temperature.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_temperature_refreshes_so_the_policy_catches_up() -> None:
    """The write reads the policy; the display must not wait for the next poll."""
    e = _entity({"heating_policy": "INDIVIDUAL_SCHEDULE", "thermostat_target_temperature": 19.0})

    await e.async_set_temperature(**{ATTR_TEMPERATURE: 18.0})

    e.coordinator.async_request_refresh.assert_called_once()


@pytest.mark.asyncio
async def test_set_temperature_does_not_refresh_when_the_write_fails() -> None:
    e = _entity({"heating_policy": "MANUAL"})
    e.coordinator.api.async_set_thermostat_target_temperature.return_value = False

    await e.async_set_temperature(**{ATTR_TEMPERATURE: 18.0})

    e.coordinator.async_request_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_leaving_frost_for_a_setpoint_drops_the_protective_policy() -> None:
    """The cloud writes MANUAL; the card must not show Hors-gel next to 16,5 °C."""
    e = _entity({"heating_policy": "FROST_PROTECTION", "thermostat_target_temperature": 7.0})

    await e.async_set_temperature(**{ATTR_TEMPERATURE: 16.5})

    assert e.coordinator.update_cached_value.call_args_list == [
        call("node-1", "thermostat_target_temperature", 16.5),
        call("node-1", "heating_policy", "MANUAL"),
    ]


@pytest.mark.asyncio
async def test_leaving_off_for_a_setpoint_drops_the_off_policy() -> None:
    e = _entity({"heating_policy": "OFF", "thermostat_target_temperature": 7.0})

    await e.async_set_temperature(**{ATTR_TEMPERATURE: 19.0})

    assert call("node-1", "heating_policy", "MANUAL") in (
        e.coordinator.update_cached_value.call_args_list
    )


@pytest.mark.asyncio
async def test_set_hvac_off_uses_off_policy() -> None:
    e = _entity({"heating_policy": "MANUAL", "thermostat_target_temperature": 21.0})

    await e.async_set_hvac_mode(HVACMode.OFF)

    e.coordinator.api.async_set_thermostat_policy.assert_awaited_once_with(
        "home-1", "node-1", "OFF"
    )
    e.coordinator.api.async_set_thermostat_target_temperature.assert_not_awaited()
    e.coordinator.update_cached_value.assert_called_once_with("node-1", "heating_policy", "OFF")


@pytest.mark.asyncio
async def test_set_hvac_off_falls_back_to_frost_when_policy_unsupported() -> None:
    e = _entity({"heating_policy": "MANUAL", "thermostat_target_temperature": 21.0})
    e.coordinator.api.async_set_thermostat_policy.return_value = False

    await e.async_set_hvac_mode(HVACMode.OFF)

    args = e.coordinator.api.async_set_thermostat_target_temperature.await_args.args
    assert args[2] == 7.0


@pytest.mark.asyncio
async def test_set_hvac_heat_at_the_frost_pin_keeps_the_protective_policy() -> None:
    """VTherm re-asserts HEAT at start-up while it stays in its frost preset."""
    e = _entity({"heating_policy": "FROST_PROTECTION", "thermostat_target_temperature": 7.0})

    await e.async_set_hvac_mode(HVACMode.HEAT)

    e.coordinator.api.async_set_thermostat_policy.assert_not_awaited()
    e.coordinator.update_cached_value.assert_not_called()


@pytest.mark.asyncio
async def test_set_hvac_heat_from_off_still_writes_manual_policy() -> None:
    e = _entity({"heating_policy": "OFF", "thermostat_target_temperature": 7.0})

    await e.async_set_hvac_mode(HVACMode.HEAT)

    e.coordinator.api.async_set_thermostat_policy.assert_awaited_once_with(
        "home-1", "node-1", "MANUAL"
    )


@pytest.mark.asyncio
async def test_set_hvac_heat_uses_manual_policy() -> None:
    e = _entity({"heating_policy": "OFF", "thermostat_target_temperature": 7.0})

    await e.async_set_hvac_mode(HVACMode.HEAT)

    e.coordinator.api.async_set_thermostat_policy.assert_awaited_once_with(
        "home-1", "node-1", "MANUAL"
    )
    e.coordinator.api.async_set_thermostat_target_temperature.assert_not_awaited()
    e.coordinator.update_cached_value.assert_called_once_with("node-1", "heating_policy", "MANUAL")


@pytest.mark.asyncio
async def test_set_hvac_heat_falls_back_to_default_target() -> None:
    e = _entity({"heating_policy": "OFF", "thermostat_target_temperature": 7.0})
    e.coordinator.api.async_set_thermostat_policy.return_value = False

    await e.async_set_hvac_mode(HVACMode.HEAT)

    args = e.coordinator.api.async_set_thermostat_target_temperature.await_args.args
    assert args[2] > 7.0


@pytest.mark.asyncio
async def test_set_temperature_does_not_cache_when_protective_policy_refuses() -> None:
    e = _entity({"heating_policy": "FROST_PROTECTION", "thermostat_target_temperature": 7.0})
    e.coordinator.api.async_set_thermostat_target_temperature.return_value = False

    await e.async_set_temperature(**{ATTR_TEMPERATURE: 19.5})

    e.coordinator.update_cached_value.assert_not_called()


def test_extra_state_attributes_include_the_override() -> None:
    e = _entity(
        {
            "heating_policy": "INDIVIDUAL_SCHEDULE",
            "thermostat_override_value": 19.5,
            "thermostat_override_until": "2099-01-01T00:00:00Z",
        }
    )

    assert e.extra_state_attributes == {
        "heating_policy": "INDIVIDUAL_SCHEDULE",
        "override_value": 19.5,
        "override_until": "2099-01-01T00:00:00Z",
    }
