"""Home Assistant hears about the optimistic write before the command returns (#296)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from enki.climate import EnkiThermostatClimate
from enki.coordinator import EnkiCoordinator
from enki.domain.models import EnkiDevice
from enki.light import EnkiFanLightEntity
from homeassistant.exceptions import HomeAssistantError


def _cadix() -> EnkiDevice:
    return EnkiDevice(
        home_id="home-1",
        device_id="dev-1",
        node_id="node-cadix",
        device_name="Ventilateur",
        device_type="ceiling_fans",
        is_enabled=True,
        state="ACTIVE",
        capabilities=["switch_electrical_power", "check_electrical_power"],
        main_change_capability_endpoints=[1, 3],
        last_reported_value={
            "power": "ON",
            "light_power": "ON",
            "electrical_endpoints": [
                {"id": 1, "lastReportedValue": "ON"},
                {"id": 3, "lastReportedValue": "ON"},
            ],
        },
    )


def _coordinator(device: EnkiDevice, refreshes: list) -> EnkiCoordinator:
    coordinator = EnkiCoordinator.__new__(EnkiCoordinator)
    coordinator.data = [device]
    coordinator._overrides = {}
    coordinator._suspend_notify = False
    coordinator._fan_light_restore = {}
    coordinator.hass = MagicMock()
    coordinator.api = MagicMock()
    coordinator.async_set_updated_data = lambda data: refreshes.append(data)
    coordinator.async_request_refresh = MagicMock()
    return coordinator


@pytest.mark.asyncio
async def test_the_refresh_reaches_home_assistant_before_the_command_returns() -> None:
    """Writing the cache is not enough: a batch that spans the await hides it."""
    device = _cadix()
    refreshes: list = []
    coordinator = _coordinator(device, refreshes)
    seen_during_call: list[int] = []

    async def slow_command(*args, **kwargs):
        seen_during_call.append(len(refreshes))

    coordinator.api.async_switch_electrical_power = slow_command
    light = EnkiFanLightEntity(coordinator, device, endpoint_id=1, suffix="main")

    await light.async_turn_off()

    assert seen_during_call == [1], "Home Assistant was told only after the command returned"


def _thermostat() -> EnkiDevice:
    return EnkiDevice(
        home_id="home-1",
        device_id="dev-1",
        node_id="node-1",
        device_name="Radiateur",
        device_type="heaters_and_pilot_wires",
        is_enabled=True,
        state="ACTIVE",
        capabilities=["change_thermostat_target_temperature"],
        last_reported_value={
            "heating_policy": "MANUAL",
            "thermostat_target_temperature": 19.0,
        },
    )


@pytest.mark.asyncio
async def test_the_preset_reaches_home_assistant_before_the_policy_write_returns() -> None:
    """Selecting a preset flips the card on the click, not after the round trip."""
    device = _thermostat()
    refreshes: list = []
    coordinator = _coordinator(device, refreshes)
    seen_during_call: list[int] = []

    async def slow_policy(*args, **kwargs):
        seen_during_call.append(len(refreshes))
        return True

    coordinator.api.async_set_thermostat_policy = slow_policy
    entity = EnkiThermostatClimate(coordinator, device)

    await entity.async_set_preset_mode("frost")

    assert seen_during_call == [2], (
        "policy and setpoint must reach Home Assistant before the command returns"
    )
    assert device.reported.heating_policy == "FROST_PROTECTION"
    assert device.reported.thermostat_target_temperature == 7.0


@pytest.mark.asyncio
async def test_a_refused_policy_write_puts_the_previous_preset_back() -> None:
    """An unapplied 400 must not leave a preset the radiator does not hold."""
    device = _thermostat()
    refreshes: list = []
    coordinator = _coordinator(device, refreshes)

    async def refused_policy(*args, **kwargs):
        return False

    coordinator.api.async_set_thermostat_policy = refused_policy
    entity = EnkiThermostatClimate(coordinator, device)

    with pytest.raises(HomeAssistantError):
        await entity.async_set_preset_mode("frost")

    assert device.reported.heating_policy == "MANUAL"
    assert device.reported.thermostat_target_temperature == 19.0
    assert len(refreshes) == 3, "the rollback must re-render both the policy and the setpoint"
