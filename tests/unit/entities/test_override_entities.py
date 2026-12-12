"""Tests for the override datetime entity and cancel button."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from enki.button import EnkiCancelOverrideButton
from enki.datetime import EnkiOverrideEndDateTime
from enki.domain.models import EnkiDevice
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


def _coordinator(device: EnkiDevice) -> MagicMock:
    coordinator = MagicMock()
    coordinator.last_update_success = True
    coordinator.get_device_by_node = lambda node_id: device
    coordinator.update_cached_value = MagicMock()
    coordinator.api.async_set_thermostat_override_end_time = AsyncMock(
        return_value="2099-02-01T12:00:00Z"
    )
    coordinator.api.async_cancel_thermostat_override = AsyncMock(return_value=True)
    return coordinator


def _date_entity(reported: dict) -> EnkiOverrideEndDateTime:
    device = _device(last_reported_value=reported)
    return EnkiOverrideEndDateTime(_coordinator(device), device)


def _button(reported: dict) -> EnkiCancelOverrideButton:
    device = _device(last_reported_value=reported)
    return EnkiCancelOverrideButton(_coordinator(device), device)


def test_datetime_reports_the_override_end() -> None:
    e = _date_entity({"thermostat_override_until": "2099-01-01T00:00:00+01:00"})

    assert e.native_value == datetime(2099, 1, 1, tzinfo=timezone(timedelta(hours=1)))
    assert e.available is True


def test_datetime_is_unavailable_without_override() -> None:
    e = _date_entity({})

    assert e.native_value is None
    assert e.available is False


@pytest.mark.asyncio
async def test_datetime_sets_the_end_time() -> None:
    e = _date_entity({"thermostat_override_until": "2099-01-01T00:00:00Z"})
    value = datetime(2099, 2, 1, 12, 0, tzinfo=UTC)

    await e.async_set_value(value)

    e.coordinator.api.async_set_thermostat_override_end_time.assert_awaited_once_with(
        "home-1", "node-1", value
    )
    e.coordinator.update_cached_value.assert_called_once_with(
        "node-1", "thermostat_override_until", "2099-02-01T12:00:00Z"
    )


@pytest.mark.asyncio
async def test_datetime_rejects_the_past() -> None:
    e = _date_entity({"thermostat_override_until": "2099-01-01T00:00:00Z"})

    with pytest.raises(HomeAssistantError):
        await e.async_set_value(datetime(2020, 1, 1, tzinfo=UTC))

    e.coordinator.api.async_set_thermostat_override_end_time.assert_not_awaited()


@pytest.mark.asyncio
async def test_datetime_rejects_without_active_override() -> None:
    e = _date_entity({})
    e.coordinator.api.async_set_thermostat_override_end_time.return_value = None

    with pytest.raises(HomeAssistantError):
        await e.async_set_value(datetime(2099, 2, 1, 12, 0, tzinfo=UTC))


def test_button_availability_follows_the_override() -> None:
    assert _button({"thermostat_override_until": "2099-01-01T00:00:00Z"}).available is True
    assert _button({}).available is False


@pytest.mark.asyncio
async def test_button_cancels_and_clears_the_override() -> None:
    e = _button({"thermostat_override_until": "2099-01-01T00:00:00Z"})

    await e.async_press()

    e.coordinator.api.async_cancel_thermostat_override.assert_awaited_once_with("home-1", "node-1")
    assert e.coordinator.update_cached_value.call_count == 2
    e.coordinator.update_cached_value.assert_any_call("node-1", "thermostat_override_value", None)
    e.coordinator.update_cached_value.assert_any_call("node-1", "thermostat_override_until", None)


@pytest.mark.asyncio
async def test_button_press_without_override_does_nothing() -> None:
    e = _button({})
    e.coordinator.api.async_cancel_thermostat_override.return_value = False

    await e.async_press()

    e.coordinator.update_cached_value.assert_not_called()
