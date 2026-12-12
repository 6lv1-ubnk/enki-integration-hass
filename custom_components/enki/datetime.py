"""Datetime platform for the thermostat setpoint override end."""

from __future__ import annotations

from datetime import UTC, datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import EnkiCoordinator
from .domain.models import EnkiDevice
from .entity import EnkiEntity


def _parse_end_time(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EnkiCoordinator = entry.runtime_data
    async_add_entities(
        EnkiOverrideEndDateTime(coordinator, device)
        for device in coordinator.data or []
        if device.profile.supports_thermostat
    )


class EnkiOverrideEndDateTime(EnkiEntity, DateTimeEntity):
    """End of the active thermostat setpoint override."""

    _attr_has_entity_name = True
    _attr_translation_key = "override_end"

    def __init__(self, coordinator: EnkiCoordinator, device: EnkiDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{DOMAIN}-{device.node_id}-override-end"

    @property
    def native_value(self) -> datetime | None:
        return _parse_end_time(self._device.reported.thermostat_override_until)

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    async def async_set_value(self, value: datetime) -> None:
        if value is None:
            raise HomeAssistantError("Choose an override end time")
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        if value <= datetime.now(UTC):
            raise HomeAssistantError("The override end time must be in the future")

        end_iso = await self.coordinator.api.async_set_thermostat_override_end_time(
            self._device.home_id,
            self._device.node_id,
            value,
        )
        if end_iso is None:
            raise HomeAssistantError("No active setpoint override")
        self.coordinator.update_cached_value(
            self.node_id,
            "thermostat_override_until",
            end_iso,
        )
