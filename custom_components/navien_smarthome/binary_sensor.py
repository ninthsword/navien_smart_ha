"""High-temperature warning and live connection state."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import NavienSmartConfigEntry
from .airone import AironeDevice
from .ble_mat import is_mat_entry
from .ble_mat.entities import async_setup_mat_binary_sensors
from .boiler import BoilerDevice
from .const import AIRONE_SENSOR_KINDS, DOMAIN
from .coordinator import NavienSmartCoordinator
from .entity import (
    AironeEntity,
    BoilerEntity,
    BoilerHeatingPumpEntity,
    NavienSmartEntity,
)
from .models import NavienDevice

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NavienSmartConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if is_mat_entry(entry):
        await async_setup_mat_binary_sensors(hass, entry, async_add_entities)
        return
    coordinator = entry.runtime_data
    # The fault-bit problem sensor called any non-zero faultStatus a fault, though the bits
    # were never identified and the app shows them nowhere. They are raw sensors now.
    registry = er.async_get(hass)
    retired_unique_ids = {
        f"{boiler.device_id}_fault_status" for boiler in coordinator.boilers.values()
    }
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity.domain == "binary_sensor"
            and entity.platform == DOMAIN
            and entity.unique_id in retired_unique_ids
        ):
            registry.async_remove(entity.entity_id)
    entities: list[BinarySensorEntity] = []
    for device in (coordinator.data or {}).values():
        control = device.heat_control
        if control is not None and control.enable_safe and control.safe_value is not None:
            entities.append(NavienSmartHighTempWarning(coordinator, device))
        entities.append(NavienSmartErrorProblem(coordinator, device))

    for airone in coordinator.airone.values():
        entities.append(AironeErrorProblem(coordinator, airone))
        # With a separate monitor the alert also has to be there when the monitor shows up late.
        if airone.wants_air_sensors or airone.device_id in coordinator.separate_air_monitors:
            entities.append(AironeAirDataMissing(coordinator, airone))

    for boiler in coordinator.boilers.values():
        entities.append(BoilerHotWaterRunning(coordinator, boiler))
        entities.append(BoilerHotWaterSustained(coordinator, boiler))
        entities.append(BoilerHeatingPumpRunning(coordinator, boiler, entry))

    async_add_entities(entities)


class NavienSmartHighTempWarning(NavienSmartEntity, BinarySensorEntity):
    """Whether the setpoint step is above the high-temperature warning line.

    It blocks nothing: the app allows settings above the line too, and only shows a warning.
    """

    _attr_translation_key = "mat_high_temp_warning"
    _attr_device_class = BinarySensorDeviceClass.HEAT
    _attr_icon = "mdi:thermometer-alert"

    def __init__(self, coordinator: NavienSmartCoordinator, device: NavienDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_high_temp_warning"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        """No judgement while cooling — what the safety threshold means in cooling is unconfirmed."""
        device = self.device
        return super().available and device is not None and not device.is_cooling

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.over_safe_value


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class NavienSmartErrorProblem(NavienSmartEntity, BinarySensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """A non-zero `errorCode` is a problem."""

    _attr_translation_key = "error"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: NavienSmartCoordinator, device: NavienDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_problem"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None or device.error_code is None:
            return None
        return device.error_code != 0


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class AironeAirDataMissing(AironeEntity, BinarySensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Whether air-quality values that used to arrive have stopped arriving.

    **The problem was that nothing signalled it at all.** When the link between the air
    monitor and the room controller drops, the server starts sending only temperature and
    humidity; the remaining sensors either freeze at their last value or turn up as
    `unavailable` after a restart. No error code is sent and the poll still succeeds, so
    nothing anywhere shows it.

    The device never claims "this sensor is absent" — all we have is the observation that
    **we used to receive it and now do not**. So this reports missing data rather than a
    device fault.

    On a device with a separate air monitor (the option) it judges the latest reply alone, so
    it turns on as soon as the monitor is disconnected.
    """

    _attr_translation_key = "airone_air_data_missing"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:air-filter"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NavienSmartCoordinator, device: AironeDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_air_data_missing"
        self._separate_monitor = device.device_id in coordinator.separate_air_monitors

    def _arriving(self, device: AironeDevice) -> tuple[str, ...]:
        return device.latest_sensor_kinds if self._separate_monitor else device.sensor_kinds

    def _missing(self) -> list[str] | None:
        device = self.device
        if device is None or not device.known_sensor_kinds:
            return None
        if self._separate_monitor and device.air_monitor_connected is None:
            return None
        arriving = self._arriving(device)
        return [kind for kind in device.known_sensor_kinds if kind not in arriving]

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        missing = self._missing()
        if device is None or missing is None:
            return None
        if self._separate_monitor and device.air_monitor_connected is False:
            return True
        return bool(missing)

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None or not device.known_sensor_kinds:
            return None
        attrs: dict[str, Any] = {}
        if (missing := self._missing()) is not None:
            attrs["빠진 항목"] = [AIRONE_SENSOR_KINDS[k][0] for k in missing]
            attrs["받고 있는 항목"] = [
                AIRONE_SENSOR_KINDS[k][0] for k in self._arriving(device)
            ]
        # A value that froze and a value that stopped arriving are different things. Show both.
        if device.air_sensor_changed_utc is not None:
            attrs["마지막 값 변경 시각"] = device.air_sensor_changed_utc.isoformat()
        return attrs


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerHotWaterRunning(BoilerEntity, BinarySensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Whether hot water is being drawn right now.

    ``DHWUse`` carries the same 1=off / 2=on value the app uses for its hot-water switch.
    It turns on when a tap opens, so it can detect a shower or the washing-up.
    """

    _attr_translation_key = "boiler_hot_water_running"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_icon = "mdi:shower-head"

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_hot_water_running"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.hot_water_running

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, bool] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None or (sustained := device.hot_water_sustained) is None:
            return None
        return {"연속 사용": sustained}


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerHotWaterSustained(BoilerEntity, BinarySensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Whether hot-water use is currently reported as sustained."""

    _attr_translation_key = "boiler_hot_water_sustained"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_icon = "mdi:water-sync"

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_hot_water_sustained"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.hot_water_sustained


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerHeatingPumpRunning(BoilerHeatingPumpEntity, BinarySensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Whether the heating pump is estimated to run."""

    _attr_translation_key = "boiler_heating_pump_running"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_icon = "mdi:pump"

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: BoilerDevice,
        entry: NavienSmartConfigEntry,
    ) -> None:
        super().__init__(coordinator, device, entry)
        self._attr_unique_id = f"{device.device_id}_heating_pump_running"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        return self._pump_running


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class AironeErrorProblem(AironeEntity, BinarySensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Error state: on when either the room controller or the outdoor unit reports one."""

    _attr_translation_key = "error"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: NavienSmartCoordinator, device: AironeDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_problem"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def is_on(self) -> bool | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None or device.error_code is None:
            return None
        return device.has_error
