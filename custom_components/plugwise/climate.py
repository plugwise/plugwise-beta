"""Plugwise Climate component for Home Assistant."""

# pylint: disable=home-assistant-entity-unique-id-redundant-platform

from dataclasses import asdict, dataclass
from typing import Any, override

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityStateAttribute,
    ClimateEntityFeature,
    ClimateServiceArgument,
    HVACAction,
    HVACMode,
)
from homeassistant.const import (
    ATTR_NAME,
    ATTR_TEMPERATURE,
    STATE_OFF,
    STATE_ON,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from .const import (
    ACTIVE_PRESET,
    AVAILABLE_SCHEDULES,
    CLIMATE_MODE,
    CONTROL_STATE,
    DEV_CLASS,
    DOMAIN,
    LOCATION,
    LOGGER,
    LOWER_BOUND,
    REGULATION_MODES,
    RESOLUTION,
    SELECT_REGULATION_MODE,
    TARGET_TEMP,
    TARGET_TEMP_HIGH,
    TARGET_TEMP_LOW,
    THERMOSTAT,
    UPPER_BOUND,
)
from .coordinator import PlugwiseConfigEntry, PlugwiseDataUpdateCoordinator
from .entity import PlugwiseEntity
from .util import plugwise_command

ERROR_NO_SCHEDULE = "set_schedule_first"
PARALLEL_UPDATES = 0


def _check_for_schedule(active: bool, last_active: str) -> None:
    """Raise a HAError when no thermostat schedule has been set."""
    # last_active can be stored as None from before the plugwise v1.14.3 bump
    if not active and last_active == STATE_OFF:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=ERROR_NO_SCHEDULE,
        )


@dataclass
class PlugwiseClimateExtraStoredData(ExtraStoredData):
    """Object to hold extra stored data."""

    last_active_schedule: str | None
    previous_action_mode: str | None

    @override
    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the text data."""
        return asdict(self)

    @classmethod
    def from_dict(cls, restored: dict[str, Any]) -> PlugwiseClimateExtraStoredData:
        """Initialize a stored data object from a dict."""
        return cls(
            last_active_schedule=restored.get("last_active_schedule"),
            previous_action_mode=restored.get("previous_action_mode"),
        )


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PlugwiseConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Plugwise thermostats from a config entry."""
    coordinator = entry.runtime_data

    @callback
    def _add_entities() -> None:
        """Add Entities during init and runtime."""
        if not coordinator.new_devices:
            return

        entities: list[PlugwiseClimateEntity] = []
        gateway_name = coordinator.api.smile.name
        for device_id in coordinator.new_devices:
            device = coordinator.data[device_id]
            if gateway_name == "Adam":
                if device[DEV_CLASS] == "climate":
                    entities.append(
                        PlugwiseClimateEntity(coordinator, device_id)
                    )
                    LOGGER.debug("Add climate %s", device[ATTR_NAME])
            elif device[DEV_CLASS] == THERMOSTAT:
                entities.append(
                    PlugwiseClimateEntity(coordinator, device_id)
                )
                LOGGER.debug("Add climate %s", device[ATTR_NAME])

        async_add_entities(entities)

    _add_entities()
    entry.async_on_unload(coordinator.async_add_listener(_add_entities))


class PlugwiseClimateEntity(PlugwiseEntity, ClimateEntity, RestoreEntity):
    """Representation of a Plugwise thermostat."""

    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_translation_key = DOMAIN

    def __init__(
        self,
        coordinator: PlugwiseDataUpdateCoordinator,
        device_id: str,
    ) -> None:
        """Set up the Plugwise API."""
        super().__init__(coordinator, device_id)
        # Legacy format, kept as migrating existing unique IDs is not worth the risk
        self._attr_unique_id = f"{device_id}-climate"
        self._api = coordinator.api
        gateway_id: str = self._api.gateway_id
        self._gateway_data = coordinator.data[gateway_id]
        self._last_active_schedule = STATE_OFF
        self._location = device_id
        if (location := self.device.get(LOCATION)) is not None:
            self._location = location
        self._previous_action_mode = HVACAction.HEATING.value

        # Determine supported features
        self._attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
        if (
            self._api.cooling_present
            and self._api.smile.name != "Adam"
        ):
            self._attr_supported_features = (
                ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
            )
        if HVACMode.OFF in self.hvac_modes:
            self._attr_supported_features |= (
                ClimateEntityFeature.TURN_OFF | ClimateEntityFeature.TURN_ON
            )
        if presets := self.device.get("preset_modes", None):  # can be NONE
            self._attr_supported_features |= ClimateEntityFeature.PRESET_MODE
        self._attr_preset_modes = presets

        self._attr_max_temp = min(self.device.get(THERMOSTAT, {}).get(UPPER_BOUND, 35.0), 35.0)
        self._attr_min_temp = self.device.get(THERMOSTAT, {}).get(LOWER_BOUND, 0.0)
        # Ensure we don't drop below 0.1
        self._attr_target_temperature_step = max(
            self.device.get(THERMOSTAT, {}).get(RESOLUTION, 0.5), 0.1
        )

    @override
    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added."""
        await super().async_added_to_hass()

        extra_data = await self.async_get_last_extra_data()
        if extra_data is not None:
            data = extra_data.as_dict()
            self._last_active_schedule = data.get("last_active_schedule") or STATE_OFF
            self._previous_action_mode = (
                data.get("previous_action_mode") or HVACAction.HEATING.value
            )

    @property
    @override
    def extra_restore_state_data(self) -> PlugwiseClimateExtraStoredData:
        """Return text specific state data to be restored."""
        return PlugwiseClimateExtraStoredData(
            self._last_active_schedule,
            self._previous_action_mode,
        )

    @property
    @override
    def native_current_temperature(self) -> float | None:
        """Return the current temperature."""
        return self.device.get(THERMOSTAT, {}).get("current")

    @property
    @override
    def native_target_temperature(self) -> float | None:
        """Return the temperature we try to reach.

        Connected to the HVACMode combination of AUTO-HEAT.
        """

        return self.device.get(THERMOSTAT, {}).get(TARGET_TEMP)

    @property
    @override
    def native_target_temperature_high(self) -> float | None:
        """Return the temperature we try to reach in case of cooling.

        Connected to the HVACMode combination of AUTO-HEAT_COOL.
        """
        return self.device.get(THERMOSTAT, {}).get(TARGET_TEMP_HIGH)

    @property
    @override
    def native_target_temperature_low(self) -> float | None:
        """Return the heating temperature we try to reach in case of heating.

        Connected to the HVACMode combination AUTO-HEAT_COOL.
        """
        return self.device.get(THERMOSTAT, {}).get(TARGET_TEMP_LOW)

    @property
    @override
    def hvac_mode(self) -> HVACMode:
        """Return HVAC operation ie. auto, cool, heat, heat_cool, or off mode."""
        mode = self.device.get(CLIMATE_MODE)
        if mode is None:
            return HVACMode.HEAT  # pragma: no cover
        try:
            hvac = HVACMode(mode)
        except ValueError:  # pragma: no cover
            return HVACMode.HEAT  # pragma: no cover
        if hvac not in self.hvac_modes:
            return HVACMode.HEAT  # pragma: no cover

        return hvac

    @property
    @override
    def hvac_modes(self) -> list[HVACMode]:
        """Return a list of available HVACModes."""
        hvac_modes: list[HVACMode] = []
        if REGULATION_MODES in self._gateway_data:
            hvac_modes.append(HVACMode.OFF)

        if self.device[AVAILABLE_SCHEDULES] != [STATE_OFF]:
            hvac_modes.append(HVACMode.AUTO)

        if self._api.cooling_present:
            if REGULATION_MODES in self._gateway_data:
                if "heating" in self._gateway_data[REGULATION_MODES]:
                    hvac_modes.append(HVACMode.HEAT)
                if "cooling" in self._gateway_data[REGULATION_MODES]:
                    hvac_modes.append(HVACMode.COOL)
            else:
                hvac_modes.append(HVACMode.HEAT_COOL)
        else:
            hvac_modes.append(HVACMode.HEAT)

        return hvac_modes

    @property
    @override
    def hvac_action(self) -> HVACAction:  # pw-beta add to Core
        """Return the current running hvac operation if supported."""
        # Keep track of the previous hvac_action mode.
        # When no cooling available, _previous_action_mode is always heating
        if (
            REGULATION_MODES in self._gateway_data
            and HVACAction.COOLING.value in self._gateway_data[REGULATION_MODES]
        ):
            mode = self._gateway_data[SELECT_REGULATION_MODE]
            if mode in (HVACAction.COOLING.value, HVACAction.HEATING.value):
                self._previous_action_mode = mode

        if (action := self.device.get(CONTROL_STATE)) is not None:
            return HVACAction(action)

        return HVACAction.IDLE

    @property
    @override
    def preset_mode(self) -> str | None:
        """Return the current preset mode."""
        return self.device.get(ACTIVE_PRESET)

    @plugwise_command
    @override
    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        data: dict[str, Any] = {}
        if ATTR_TEMPERATURE in kwargs:
            data[TARGET_TEMP] = kwargs.get(ATTR_TEMPERATURE)
        if ClimateEntityStateAttribute.TARGET_TEMP_HIGH in kwargs:
            data[TARGET_TEMP_HIGH] = kwargs.get(
                ClimateEntityStateAttribute.TARGET_TEMP_HIGH
            )
        if ClimateEntityStateAttribute.TARGET_TEMP_LOW in kwargs:
            data[TARGET_TEMP_LOW] = kwargs.get(
                ClimateEntityStateAttribute.TARGET_TEMP_LOW
            )

        # Upstream removed input-valid check

        if mode := kwargs.get(ClimateServiceArgument.HVAC_MODE):
            await self.async_set_hvac_mode(mode)

        await self._api.set_temperature(self._location, data)

    def _regulation_mode_for_hvac(self, hvac_mode: HVACMode) -> str:
        """Return the API regulation value for a manual HVAC mode.

        The function inputs are limited to the HVACModes HEAT and COOL.
        """
        if hvac_mode == HVACMode.HEAT:
            mode = HVACAction.HEATING.value
        if hvac_mode == HVACMode.COOL:
            mode = HVACAction.COOLING.value
        return mode

    @plugwise_command
    @override
    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set the HVAC mode (off, heat, cool, heat_cool, or auto/schedule)."""

        # Early exit if no mode change
        if hvac_mode == self.hvac_mode:
            return

        # Adam only: set to HVACMode.OFF
        if hvac_mode == HVACMode.OFF:
            await self._api.set_regulation_mode(hvac_mode.value)
            return

        current_schedule = self.device["select_schedule"]
        schedule_is_active = current_schedule != STATE_OFF
        desired_schedule = (
            current_schedule if schedule_is_active else self._last_active_schedule
        )
        # Adam only: transition from HVACMode.OFF
        if self.hvac_mode == HVACMode.OFF:
            if hvac_mode == HVACMode.AUTO:
                _check_for_schedule(schedule_is_active, self._last_active_schedule)
                await self._api.set_schedule_state(
                    self._location, desired_schedule, STATE_ON
                )
                await self._api.set_regulation_mode(self._previous_action_mode)
                return

            # Transition to manual mode
            if schedule_is_active:
                await self._api.set_schedule_state(
                    self._location, current_schedule, STATE_OFF,
                )
                self._last_active_schedule = current_schedule
            regulation = self._regulation_mode_for_hvac(hvac_mode)
            await self._api.set_regulation_mode(regulation)
            return

        # Common - transition from auto = schedule off
        if self.hvac_mode == HVACMode.AUTO:
            await self._api.set_schedule_state(
                self._location, current_schedule, STATE_OFF,
            )
            self._last_active_schedule = current_schedule
            return

        # Common - transition to auto = schedule on
        _check_for_schedule(schedule_is_active, self._last_active_schedule)
        await self._api.set_schedule_state(self._location, desired_schedule, STATE_ON)

    @plugwise_command
    @override
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set the preset mode."""
        await self._api.set_preset(self._location, preset_mode)
