"""Enki integration for Home Assistant."""

from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime as dt_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_extract_entity_ids

from .const import DOMAIN
from .exceptions import EnkiAuthError, EnkiConnectionError
from .notifications import EnkiNotifier, notify_for_connection_error

if TYPE_CHECKING:
    from .coordinator import EnkiCoordinator

__version__ = json.loads((Path(__file__).parent / "manifest.json").read_text(encoding="utf-8"))[
    "version"
]

PLATFORMS: list[Platform] = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.DATETIME,
    Platform.EVENT,
    Platform.FAN,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.UPDATE,
]

type EnkiConfigEntry = ConfigEntry[EnkiCoordinator]


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate config entries (required on this module for HA 2026.x+)."""
    from .migration import async_migrate_entry as migrate_entry

    return await migrate_entry(hass, config_entry)


def _resolve_override_target(hass: HomeAssistant, entity_id: str) -> tuple[Any, Any] | None:
    """Resolve an Enki thermostat entity to its coordinator and device."""
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    if entry is None or entry.platform != DOMAIN:
        return None

    unique_id = entry.unique_id or ""
    prefix = f"{DOMAIN}-"
    suffix = "-thermostat"
    if not unique_id.startswith(prefix) or not unique_id.endswith(suffix):
        return None
    node_id = unique_id[len(prefix) : -len(suffix)]

    for config_entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = getattr(config_entry, "runtime_data", None)
        if coordinator is None:
            continue
        device = coordinator.get_device_by_node(node_id)
        if device is not None:
            return coordinator, device
    return None


async def _async_set_override_end_time(call: ServiceCall) -> None:
    """Handle enki.set_override_end_time for one or more thermostats."""
    end_time = call.data.get("end_time")
    if not isinstance(end_time, dt_datetime):
        raise HomeAssistantError("end_time must be a datetime")
    if end_time.tzinfo is None:
        end_time = end_time.replace(tzinfo=UTC)
    if end_time <= dt_datetime.now(UTC):
        raise HomeAssistantError("The override end time must be in the future")

    entity_ids = await async_extract_entity_ids(call)
    if not entity_ids:
        raise HomeAssistantError("Target an Enki climate entity")

    resolved = False
    for entity_id in entity_ids:
        target = _resolve_override_target(call.hass, entity_id)
        if target is None:
            continue
        resolved = True
        coordinator, device = target
        end_iso = await coordinator.api.async_set_thermostat_override_end_time(
            device.home_id,
            device.node_id,
            end_time,
        )
        if end_iso is None:
            raise HomeAssistantError(f"No active setpoint override for {entity_id}")
        coordinator.update_cached_value(
            device.node_id,
            "thermostat_override_until",
            end_iso,
        )
    if not resolved:
        raise HomeAssistantError("Target an Enki climate entity")


async def _async_cancel_override(call: ServiceCall) -> None:
    """Handle enki.cancel_override for one or more thermostats."""
    entity_ids = await async_extract_entity_ids(call)
    if not entity_ids:
        raise HomeAssistantError("Target an Enki climate entity")

    resolved = False
    for entity_id in entity_ids:
        target = _resolve_override_target(call.hass, entity_id)
        if target is None:
            continue
        resolved = True
        coordinator, device = target
        if await coordinator.api.async_cancel_thermostat_override(
            device.home_id,
            device.node_id,
        ):
            coordinator.update_cached_value(
                device.node_id,
                "thermostat_override_value",
                None,
            )
            coordinator.update_cached_value(
                device.node_id,
                "thermostat_override_until",
                None,
            )
    if not resolved:
        raise HomeAssistantError("Target an Enki climate entity")


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the override services once for every config entry."""
    hass.services.async_register(
        DOMAIN,
        "set_override_end_time",
        _async_set_override_end_time,
        schema=vol.Schema(
            {
                vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
                vol.Required("end_time"): cv.datetime,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "cancel_override",
        _async_cancel_override,
        schema=vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_ids}),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: EnkiConfigEntry) -> bool:
    from .coordinator import EnkiCoordinator

    coordinator = EnkiCoordinator(hass, entry)
    notifier = EnkiNotifier(hass, entry)

    # The API owns its aiohttp session; HA retries a failed setup, so every
    # abandoned coordinator must close it or sessions pile up.
    try:
        await coordinator.api.async_connect()
    except EnkiAuthError as err:
        await coordinator.api.async_close()
        # Trigger HA's reauth flow so the user re-enters the password inline.
        raise ConfigEntryAuthFailed(f"Invalid Enki credentials: {err}") from err
    except EnkiConnectionError as err:
        await coordinator.api.async_close()
        notify_for_connection_error(notifier, err)
        raise ConfigEntryNotReady(f"Cannot reach Enki cloud: {err}") from err

    entry.runtime_data = coordinator

    try:
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await coordinator.api.async_close()
        raise

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: EnkiConfigEntry) -> None:
    """Reload on a settings change, and only on a settings change.

    Every write to the entry lands here, including the one an ordinary poll makes
    when Keycloak rotates a federated account's refresh token (#325). Reloading
    on that would restart the integration on the first poll after every restart,
    and the reload would rotate the token again.
    """
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None or coordinator.options_changed():
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: EnkiConfigEntry) -> bool:
    EnkiNotifier(hass, entry).dismiss_all()
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.api.async_close()
    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    config_entry: EnkiConfigEntry,
    device_entry: dr.DeviceEntry,
) -> bool:
    """Allow removing orphaned devices from the UI."""
    return True
