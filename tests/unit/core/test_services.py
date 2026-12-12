"""Tests for the override services and their entity resolution."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from enki import (
    _async_cancel_override,
    _async_set_override_end_time,
    _resolve_override_target,
    async_setup,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.asyncio
async def test_override_services_are_registered() -> None:
    hass = MagicMock()

    assert await async_setup(hass, {}) is True

    assert hass.services.async_register.call_count == 2
    names = {call.args[1] for call in hass.services.async_register.call_args_list}
    assert names == {"set_override_end_time", "cancel_override"}


def test_resolve_override_target_reads_the_node_from_the_unique_id(monkeypatch) -> None:
    hass = MagicMock()
    registry = MagicMock()
    registry.async_get.return_value = MagicMock(
        platform="enki",
        unique_id="enki-node-1-thermostat",
    )
    monkeypatch.setattr("enki.er", MagicMock(async_get=lambda hass: registry))

    coordinator = MagicMock()
    device = MagicMock()
    coordinator.get_device_by_node.return_value = device
    hass.config_entries.async_entries.return_value = [MagicMock(runtime_data=coordinator)]

    assert _resolve_override_target(hass, "climate.radiator_thermostat") == (
        coordinator,
        device,
    )
    coordinator.get_device_by_node.assert_called_once_with("node-1")


def test_resolve_override_target_ignores_other_platforms(monkeypatch) -> None:
    hass = MagicMock()
    registry = MagicMock()
    registry.async_get.return_value = MagicMock(
        platform="other",
        unique_id="enki-node-1-thermostat",
    )
    monkeypatch.setattr("enki.er", MagicMock(async_get=lambda hass: registry))

    assert _resolve_override_target(hass, "climate.radiator_thermostat") is None


@pytest.mark.asyncio
async def test_set_override_end_time_handler_updates_the_cache(monkeypatch) -> None:
    hass = MagicMock()
    end_time = datetime(2099, 1, 1, 12, 0, tzinfo=UTC)
    call = MagicMock(hass=hass, data={"end_time": end_time})

    coordinator = MagicMock()
    device = MagicMock(home_id="home-1", node_id="node-1")
    coordinator.api.async_set_thermostat_override_end_time = AsyncMock(
        return_value="2099-01-01T12:00:00Z"
    )
    monkeypatch.setattr("enki.async_extract_entity_ids", AsyncMock(return_value={"climate.x"}))
    monkeypatch.setattr(
        "enki._resolve_override_target",
        lambda hass, entity_id: (coordinator, device),
    )

    await _async_set_override_end_time(call)

    coordinator.api.async_set_thermostat_override_end_time.assert_awaited_once_with(
        "home-1", "node-1", end_time
    )
    coordinator.update_cached_value.assert_called_once_with(
        "node-1", "thermostat_override_until", "2099-01-01T12:00:00Z"
    )


@pytest.mark.asyncio
async def test_set_override_end_time_handler_rejects_the_past(monkeypatch) -> None:
    call = MagicMock(
        hass=MagicMock(),
        data={"end_time": datetime(2020, 1, 1, tzinfo=UTC)},
    )
    coordinator = MagicMock()
    coordinator.api.async_set_thermostat_override_end_time = AsyncMock()
    monkeypatch.setattr("enki.async_extract_entity_ids", AsyncMock(return_value={"climate.x"}))
    monkeypatch.setattr(
        "enki._resolve_override_target",
        lambda hass, entity_id: (coordinator, MagicMock()),
    )

    with pytest.raises(HomeAssistantError):
        await _async_set_override_end_time(call)

    coordinator.api.async_set_thermostat_override_end_time.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_override_end_time_handler_requires_an_override(monkeypatch) -> None:
    call = MagicMock(
        hass=MagicMock(),
        data={"end_time": datetime(2099, 1, 1, tzinfo=UTC)},
    )
    coordinator = MagicMock()
    coordinator.api.async_set_thermostat_override_end_time = AsyncMock(return_value=None)
    monkeypatch.setattr("enki.async_extract_entity_ids", AsyncMock(return_value={"climate.x"}))
    monkeypatch.setattr(
        "enki._resolve_override_target",
        lambda hass, entity_id: (coordinator, MagicMock()),
    )

    with pytest.raises(HomeAssistantError):
        await _async_set_override_end_time(call)


@pytest.mark.asyncio
async def test_cancel_handler_clears_the_cache(monkeypatch) -> None:
    call = MagicMock(hass=MagicMock(), data={})
    coordinator = MagicMock()
    device = MagicMock(home_id="home-1", node_id="node-1")
    coordinator.api.async_cancel_thermostat_override = AsyncMock(return_value=True)
    monkeypatch.setattr("enki.async_extract_entity_ids", AsyncMock(return_value={"climate.x"}))
    monkeypatch.setattr(
        "enki._resolve_override_target",
        lambda hass, entity_id: (coordinator, device),
    )

    await _async_cancel_override(call)

    coordinator.api.async_cancel_thermostat_override.assert_awaited_once_with("home-1", "node-1")
    assert coordinator.update_cached_value.call_count == 2
