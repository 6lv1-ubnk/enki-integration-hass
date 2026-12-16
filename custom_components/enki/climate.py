"""Climate platform for Enki radiators and thermostats."""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import (
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import EnkiCoordinator
from .domain.airco import (
    FAN_SPEEDS,
    OPERATING_MODES,
    STATE_KEY_BY_FIELD,
    SWING_VERTICAL,
)
from .domain.models import EnkiDevice
from .entity import EnkiEntity
from .lib.heating import (
    POLICY_FROST,
    POLICY_MANUAL,
    POLICY_OFF,
    SCHEDULE_POLICIES,
    thermostat_running_to_hvac_action,
    thermostat_temperature_range,
)

# The app's own enums, confirmed against a unit reporting COOL / AUTO (#286).
_HVAC_BY_MODE = {
    "AUTO": HVACMode.AUTO,
    "COOL": HVACMode.COOL,
    "DRY": HVACMode.DRY,
    "FAN": HVACMode.FAN_ONLY,
    "HEAT": HVACMode.HEAT,
}
_MODE_BY_HVAC = {hvac: mode for mode, hvac in _HVAC_BY_MODE.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EnkiCoordinator = entry.runtime_data
    async_add_entities(
        EnkiThermostatClimate(coordinator, device)
        for device in coordinator.data or []
        if device.profile.is_climate
    )
    async_add_entities(
        EnkiAirConditionerClimate(coordinator, device)
        for device in coordinator.data or []
        if device.profile.supports_airconditioner_state
    )


class EnkiThermostatClimate(EnkiEntity, ClimateEntity):
    """Radiator thermostat with target temperature and heating action."""

    _attr_has_entity_name = True
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.OFF]
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_translation_key = "thermostat"

    def __init__(self, coordinator: EnkiCoordinator, device: EnkiDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{DOMAIN}-{device.node_id}-thermostat"
        minimum, maximum, step = thermostat_temperature_range(device.profile.possible_values)
        self._attr_min_temp = minimum
        self._attr_max_temp = maximum
        self._attr_target_temperature_step = step
        self._off_temperature = minimum
        # Last setpoint seen under MANUAL. The cloud restores it on the way back
        # from frost, and no route exposes it, so keep our own copy to predict
        # the setpoint the policy change is about to restore.
        self._last_manual_target: float | None = None

    @property
    def native_current_temperature(self) -> float | None:
        return self._device.reported.current_temperature

    @property
    def native_target_temperature(self) -> float | None:
        return self._device.reported.thermostat_target_temperature

    @property
    def supported_features(self) -> ClimateEntityFeature:
        features = ClimateEntityFeature.TARGET_TEMPERATURE
        if self.preset_modes is not None:
            features |= ClimateEntityFeature.PRESET_MODE
        return features

    @property
    def preset_modes(self) -> list[str] | None:
        # Only expose presets once policies/current has answered: a model that
        # speaks thermostat-prod has no policy to write.
        #
        # `schedule` is listed so the card shows the planning and its target
        # instead of a blank preset. It is not writable: the cloud answers 400
        # (errorReason 214bb0_10004) on a bare INDIVIDUAL_SCHEDULE policy, and
        # the app switches plans through the schedule endpoints, not the policy
        # one. Selecting it says so rather than failing silently.
        return ["schedule", "manual", "frost"] if self._device.reported.heating_policy else None

    @property
    def preset_mode(self) -> str | None:
        policy = self._device.reported.heating_policy
        if policy in SCHEDULE_POLICIES:
            return "schedule"
        if policy == POLICY_FROST:
            return "frost"
        if policy == POLICY_MANUAL:
            return "manual"
        return None

    @property
    def hvac_mode(self) -> HVACMode:
        policy = self._device.reported.heating_policy
        if policy == POLICY_OFF:
            return HVACMode.OFF
        if policy in {POLICY_MANUAL, POLICY_FROST, *SCHEDULE_POLICIES}:
            return HVACMode.HEAT
        target = self.native_target_temperature
        if target is not None and target <= self._off_temperature:
            return HVACMode.OFF
        return HVACMode.HEAT

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attributes: dict[str, Any] = {}
        policy = self._device.reported.heating_policy
        if policy:
            attributes["heating_policy"] = policy
        override_value = self._device.reported.thermostat_override_value
        if override_value is not None:
            attributes["override_value"] = override_value
        override_until = self._device.reported.thermostat_override_until
        if override_until:
            attributes["override_until"] = override_until
        return attributes

    @property
    def hvac_action(self) -> HVACAction | None:
        action = thermostat_running_to_hvac_action(self._device.reported.thermostat_running_state)
        if action == "heating":
            return HVACAction.HEATING
        if action == "idle":
            return HVACAction.IDLE
        if action == "cooling":
            return HVACAction.COOLING
        return None

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            if self._device.reported.heating_policy == POLICY_OFF:
                return
            if await self.coordinator.api.async_set_thermostat_policy(
                self._device.home_id,
                self._device.node_id,
                POLICY_OFF,
            ):
                self.coordinator.update_cached_value(
                    self.node_id,
                    "heating_policy",
                    POLICY_OFF,
                )
                # The policy write may leave the override behind or settle it;
                # re-read now rather than after the poll.
                self.coordinator.async_request_refresh()
                return
            await self.async_set_temperature(**{ATTR_TEMPERATURE: self._off_temperature})
            return
        if hvac_mode != HVACMode.HEAT:
            return
        if self._device.reported.heating_policy == POLICY_FROST:
            target = self.native_target_temperature
            if target is not None and target <= self._off_temperature:
                # VTherm re-asserts hvac_mode HEAT at start-up while keeping its
                # frost preset (the target is the range minimum): writing MANUAL
                # here dropped the FROST_PROTECTION the bridge had written.
                return
        if self._device.reported.heating_policy == POLICY_MANUAL:
            target = self.native_target_temperature
            if target is not None and target > self._off_temperature:
                return
        if await self.coordinator.api.async_set_thermostat_policy(
            self._device.home_id,
            self._device.node_id,
            POLICY_MANUAL,
        ):
            self.coordinator.update_cached_value(
                self.node_id,
                "heating_policy",
                POLICY_MANUAL,
            )
            self.coordinator.async_request_refresh()
            return
        target = self.native_target_temperature
        if target is not None and target > self._off_temperature:
            return
        step = self._attr_target_temperature_step or 1.0
        default_target = min(float(self._attr_max_temp), self._off_temperature + step)
        await self.async_set_temperature(**{ATTR_TEMPERATURE: default_target})

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        # Leaving FROST_PROTECTION or OFF for a setpoint writes MANUAL, and the
        # card must not keep advertising the protective policy next to the new
        # value: patch the policy the write is about to install.
        policy_before = self._device.reported.heating_policy
        if (
            policy_before in {POLICY_FROST, POLICY_OFF}
            and float(temperature) <= self._off_temperature
        ):
            # The range minimum is the frost pin, not a request to heat. VTherm
            # resends its target 2 s after switching a radiator to heat, and that
            # resend landed on the FROST_PROTECTION the bridge had just written,
            # dropping it back to MANUAL (seen on a BE_ELHE_1, 2026-12-13). A
            # setpoint at the pin leaves the protective policy alone.
            return
        with self.coordinator.optimistic(self.node_id):
            applied = await self.coordinator.api.async_set_thermostat_target_temperature(
                self._device.home_id,
                self._device.node_id,
                float(temperature),
                floor=float(self._off_temperature),
            )
            if applied:
                self.coordinator.update_cached_value(
                    self.node_id,
                    "thermostat_target_temperature",
                    float(temperature),
                )
                if policy_before in {POLICY_FROST, POLICY_OFF}:
                    self.coordinator.update_cached_value(
                        self.node_id,
                        "heating_policy",
                        POLICY_MANUAL,
                    )
        if applied:
            # The write reads the policy to pick its route (policy or
            # derogation) and may have just created an override, so the entity
            # already knows more than its cached state does: pull the display
            # forward instead of waiting out the 30 s poll. Without this, a
            # setpoint sent while the app had moved to a schedule showed the
            # stale policy for the rest of the cycle.
            self.coordinator.async_request_refresh()

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode == "schedule":
            # Probed on a BE_ELHE_1: the policy route answers 400 /
            # 214bb0_10004 for a bare INDIVIDUAL_SCHEDULE, and the app switches
            # plans through the schedule endpoints, not the policy one. Refuse
            # here instead of posting a request the cloud rejects.
            raise HomeAssistantError(
                "The Enki app owns the planning: choose “Planning” under "
                "Type de pilotage in the app. Home Assistant can only read it."
            )
        if preset_mode == "manual":
            policy_type = POLICY_MANUAL
        elif preset_mode == "frost":
            policy_type = POLICY_FROST
        else:
            return

        # Remember the setpoint a policy change is about to take away: the cloud
        # restores it when MANUAL comes back, and nothing exposes it meanwhile.
        # The range minimum is not a manual setpoint: it is the value a frost
        # policy pins, and the card can still be showing it when MANUAL is
        # selected. Remembering it made every later manual press predict 7 °C
        # until the next poll put the real setpoint back (seen on a BE_ELHE_1).
        if self._device.reported.heating_policy == POLICY_MANUAL:
            target = self.native_target_temperature
            if target is not None and target > self._off_temperature:
                self._last_manual_target = float(target)

        # Patch policy *and* setpoint before awaiting: the cloud moves both on a
        # policy change, and patching only the policy left the card advertising
        # "Hors-gel 16,5 °C" until the next poll. Frost pins the setpoint to the
        # range minimum, manual brings back the setpoint remembered above. The
        # block undoes both when the write raises or comes back unapplied.
        predicted = self._off_temperature if preset_mode == "frost" else self._last_manual_target
        with self.coordinator.optimistic(self.node_id):
            self.coordinator.update_cached_value(
                self.node_id,
                "heating_policy",
                policy_type,
            )
            if predicted is not None and predicted != self.native_target_temperature:
                self.coordinator.update_cached_value(
                    self.node_id,
                    "thermostat_target_temperature",
                    float(predicted),
                )
            applied = await self.coordinator.api.async_set_thermostat_policy(
                self._device.home_id,
                self._device.node_id,
                policy_type,
            )
            if not applied:
                raise HomeAssistantError(f"The Enki cloud did not apply the {preset_mode} preset")

        # Reconcile straight away instead of waiting out the 30 s poll: the
        # policy change moves the setpoint and may settle the override, which
        # the override read caches for a minute.
        self.coordinator.async_request_refresh()


class EnkiAirConditionerClimate(EnkiEntity, ClimateEntity):
    """Equation air conditioner: mode, setpoint and fan speed (#286).

    Every write carries the whole state, so each command is built from what the
    last poll read. Changing the temperature alone would otherwise blank the
    mode, the fan speed and the comfort toggles.
    """

    _attr_has_entity_name = True
    _attr_hvac_modes = [HVACMode.OFF, *(_HVAC_BY_MODE[mode] for mode in OPERATING_MODES)]
    _attr_fan_modes = [speed.lower() for speed in FAN_SPEEDS]
    _attr_swing_modes = [step.lower() for step in SWING_VERTICAL]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_translation_key = "air_conditioner"

    def __init__(self, coordinator: EnkiCoordinator, device: EnkiDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{DOMAIN}-{device.node_id}-air-conditioner"
        # Only the vertical louvre is offered. The API answers for both whatever
        # the hardware has, both sit at AUTO at rest, and nothing in the app
        # distinguishes them, so there is no way to tell a real one from an inert
        # one. On the only unit measured, the horizontal never moved (#286). The
        # value is still read and carried through writes, so adding the control
        # back is a few lines the day someone has that louvre.
        if "airco_swing_vertical" in device.last_reported_value:
            self._attr_supported_features |= ClimateEntityFeature.SWING_MODE

    @property
    def _state(self) -> dict[str, Any]:
        return self._device.last_reported_value

    @property
    def native_current_temperature(self) -> float | None:
        return self._device.reported.airco_current_temperature

    @property
    def native_target_temperature(self) -> float | None:
        return self._device.reported.airco_target_temperature

    @property
    def hvac_mode(self) -> HVACMode | None:
        if self._device.reported.airco_power == "OFF":
            return HVACMode.OFF
        mode = self._device.reported.airco_operating_mode
        return _HVAC_BY_MODE.get(mode or "")

    @property
    def fan_mode(self) -> str | None:
        return self._option(self._device.reported.airco_fan_speed, self._attr_fan_modes)

    @property
    def swing_mode(self) -> str | None:
        return self._option(self._state.get("airco_swing_vertical"), self._attr_swing_modes)

    @staticmethod
    def _option(value: Any, allowed: list[str]) -> str | None:
        """Home Assistant logs an error for every value outside the declared list."""
        if not isinstance(value, str):
            return None
        lowered = value.lower()
        return lowered if lowered in allowed else None

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        await self._async_write(airco_swing_vertical=swing_mode.upper())

    async def _async_write(self, **changes: Any) -> None:
        # The write carries the whole state, so it is built from what was read
        # before the cache is patched.
        state = dict(self._state)
        with self.coordinator.optimistic(self.node_id):
            # The batch has to close before the await: suspending notifications
            # across the command hides the write until the cloud answers (#296).
            with self.coordinator.batch_updates():
                for field, value in changes.items():
                    # Swing changes come keyed by state key already, the rest by API field.
                    key = STATE_KEY_BY_FIELD.get(field, field)
                    self.coordinator.update_cached_value(self.node_id, key, value)
            await self.coordinator.api.async_set_airconditioner_state(
                self._device.home_id,
                self._device.node_id,
                state,
                **changes,
            )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is not None:
            await self._async_write(targetTemperature=float(temperature))

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self._async_write(fanSpeed=fan_mode.upper())

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self._async_write(power="OFF")
            return
        mode = _MODE_BY_HVAC.get(hvac_mode)
        if mode is None:
            return
        # Leaving a mode on a unit that is off should also turn it back on.
        await self._async_write(power="ON", operatingMode=mode)
