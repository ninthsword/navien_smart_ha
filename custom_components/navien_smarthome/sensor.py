"""Operating state and error codes."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfTemperature,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from . import NavienSmartConfigEntry
from .airone import AironeDevice, as_number, level_text, text_or_none
from .ble_mat import is_mat_entry
from .ble_mat.entities import async_setup_mat_sensors
from .boiler import (
    BOILER_OPERATION_MODE_NAMES,
    BOILER_RESERVATION_FEATURES,
    BOILER_STATE_HEATING,
    BOILER_STATE_IDLE,
    BOILER_STATE_OFF,
    BoilerDevice,
)
from .const import (
    AIRONE_CONTROLLER_KINDS,
    AIRONE_INFERRED_UNITS,
    AIRONE_SENSOR_KINDS,
    DOMAIN,
    LEGACY_EXTRA_FIELDS,
    LEGACY_VALUE_TABLES,
)
from .coordinator import NavienSmartCoordinator
from .entity import (
    AironeEntity,
    AironeMonitorEntity,
    BoilerEntity,
    BoilerHeatingPumpEntity,
    NavienSmartEntity,
    boiler_entities_as_declared,
)
from .models import NavienDevice

PARALLEL_UPDATES = 0

AIRONE_SENSOR_TRANSLATION_KEYS = {
    "pm1Dot0": "airone_air_pm1",
    "pm2Dot5": "airone_air_pm25",
    "pm10": "airone_air_pm10",
    "co2": "airone_air_co2",
    "tvoc": "airone_air_tvoc",
    "radon": "airone_air_radon",
    "temperature": "airone_air_temperature",
    "humidity": "airone_air_humidity",
    "total": "airone_air_total",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NavienSmartConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if is_mat_entry(entry):
        await async_setup_mat_sensors(hass, entry, async_add_entities)
        return
    coordinator = entry.runtime_data
    registry = er.async_get(hass)
    retired_unique_ids = {
        f"{boiler.device_id}_daily_gas_usage" for boiler in coordinator.boilers.values()
    }
    # The controller sensors exist only while 별도 공기질측정기 사용 is on for the device.
    retired_unique_ids.update(
        f"{device_id}_controller_{kind}"
        for device_id in coordinator.airone
        if device_id not in coordinator.separate_air_monitors
        for kind in AIRONE_CONTROLLER_KINDS
    )
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity.domain == "sensor"
            and entity.platform == DOMAIN
            and entity.unique_id in retired_unique_ids
        ):
            registry.async_remove(entity.entity_id)
    entities: list[SensorEntity] = []
    for device in (coordinator.data or {}).values():
        entities.append(NavienSmartModeSensor(coordinator, device))
        entities.append(NavienSmartErrorSensor(coordinator, device))

    for airone in coordinator.airone.values():
        entities.append(AironeStateSensor(coordinator, airone))
        entities.append(AironeErrorSensor(coordinator, airone))
        # Values only the older generation carries. **Do not count them from state**: the
        # entities are created before MQTT connects, so counting then produces none at all
        # (the same reason as for filters).
        if not airone.is_v2_generation:
            for key, _, table in LEGACY_EXTRA_FIELDS.values():
                entities.append(AironeLegacySensor(coordinator, airone, key, table))
        # The count comes from metadata. The remaining life comes from state, but the
        # entities are created before MQTT connects, so counting from state produces none.
        entities.extend(
            AironeFilterSensor(coordinator, airone, index)
            for index in range(len(airone.filter_types))
        )
        if airone.device_id in coordinator.separate_air_monitors:
            entities.extend(
                AironeControllerSensor(coordinator, airone, kind)
                for kind in AIRONE_CONTROLLER_KINDS
            )

    for boiler in coordinator.boilers.values():
        entities.append(BoilerOperatingStateSensor(coordinator, boiler))
        entities.append(BoilerOperatingModeSensor(coordinator, boiler))
        entities.extend(
            BoilerTemperatureSensor(coordinator, boiler, key, translation_key, measured)
            for key, translation_key, measured in (
                ("indoor_temperature", "boiler_indoor_temperature", True),
                ("supply_temperature", "boiler_supply_temperature", True),
                ("return_temperature", "boiler_return_temperature", True),
                ("hot_water_temperature", "boiler_hot_water_temperature", True),
                ("ondol_target_temperature", "boiler_ondol_target_temperature", False),
                ("hot_water_target_temperature", "boiler_hot_water_target_temperature", False),
                ("outside_temperature", "boiler_outside_temperature", True),
            )
        )
        entities.extend(
            BoilerFlowRateSensor(coordinator, boiler, key, translation_key)
            for key, translation_key in (
                ("hot_water_flow_rate", "boiler_hot_water_flow_rate"),
                ("heating_flow_rate", "boiler_heating_flow_rate"),
            )
        )
        entities.append(BoilerHeatingCirculationFlowSensor(coordinator, boiler, entry))
        entities.append(BoilerWifiSignalSensor(coordinator, boiler))
        entities.extend(BoilerFaultBitsSensor(coordinator, boiler, index) for index in (1, 2))
        entities.append(BoilerHumiditySensor(coordinator, boiler))
        entities.append(BoilerModeSensor(coordinator, boiler))
        entities.append(BoilerErrorSensor(coordinator, boiler))

    def boiler_declared_sensors(boiler: BoilerDevice) -> list[SensorEntity]:
        # Only what the feature declaration marks available (2): a value of 1 was seen
        # accepted and never executed (away), so it is not offered as a reading either.
        declared: list[SensorEntity] = []
        if boiler.supports_feature("gasUsageUse"):
            declared.append(BoilerMonthlyGasSensor(coordinator, boiler))
            declared.append(BoilerYesterdayGasSensor(coordinator, boiler))
        if boiler.supports_feature("heatingIntensityUse"):
            declared.append(BoilerHeatingIntensitySensor(coordinator, boiler))
        if any(boiler.supports_feature(key) for key in BOILER_RESERVATION_FEATURES):
            declared.append(BoilerReservationSensor(coordinator, boiler))
        return declared

    entities.extend(
        boiler_entities_as_declared(
            entry, coordinator, async_add_entities, boiler_declared_sensors
        )
    )
    entities.extend(_airone_air_sensors(entry, coordinator, async_add_entities))
    async_add_entities(entities)


def _airone_air_sensors(
    entry: NavienSmartConfigEntry,
    coordinator: NavienSmartCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> list[SensorEntity]:
    """Return the air-quality entities for the kinds known now, and add later kinds as they
    arrive.

    They are created only for items the server actually sent values for. The list is never
    fixed in advance.

    The first `/air-sensor` answer can be empty, or the device offline, and an air monitor can
    be fitted later. Without the listener such a kind had no entity until the next reload.

    Only devices present at setup are followed: the others have no parent device registered
    and none of their other entities, so they wait for a reload as a whole.
    """
    added: dict[str, set[str]] = {device_id: set() for device_id in coordinator.airone}

    def _fresh() -> list[SensorEntity]:
        fresh: list[SensorEntity] = []
        for device_id, kinds in added.items():
            airone = coordinator.airone.get(device_id)
            if airone is None:
                continue
            # With an air monitor registered, they attach to **its** device card. The app
            # treats it as a separate accessory too, and piling everything onto the main card
            # makes the list long and hard to read.
            monitor = airone.air_monitors[0] if airone.air_monitors else None
            for kind in airone.entity_sensor_kinds:
                if kind in kinds:
                    continue
                kinds.add(kind)
                if monitor is not None:
                    fresh.append(AironeMonitorSensor(coordinator, airone, monitor, kind))
                else:
                    fresh.append(AironeAirSensor(coordinator, airone, kind))
        return fresh

    @callback
    def _add_late() -> None:
        if fresh := _fresh():
            async_add_entities(fresh)

    entry.async_on_unload(coordinator.async_add_listener(_add_late))
    return _fresh()


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerOperatingStateSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Boiler power and heating state, confirmed from the app's display logic."""

    _attr_translation_key = "boiler_operating_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [BOILER_STATE_OFF, BOILER_STATE_IDLE, BOILER_STATE_HEATING]

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_operating_state"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.operating_state

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def icon(self) -> str:  # pyright: ignore[reportIncompatibleVariableOverride]
        if self.native_value == BOILER_STATE_OFF:
            return "mdi:radiator-off"
        if self.native_value == BOILER_STATE_HEATING:
            return "mdi:radiator"
        return "mdi:radiator-disabled"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        return {
            "operation_mode": device.operation_mode,
            "operation_busy": device.operation_busy,
        }


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerOperatingModeSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """The selected operating mode, confirmed from the NR-67D app and manual."""

    _attr_translation_key = "boiler_operating_mode"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(BOILER_OPERATION_MODE_NAMES.values())
    _attr_icon = "mdi:radiator"

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_operating_mode"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.operation_mode_name

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        return {"operation_mode": device.operation_mode}


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerTemperatureSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """One boiler temperature whose scale factor was confirmed on a real device."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: BoilerDevice,
        key: str,
        translation_key: str,
        measured: bool,
    ) -> None:
        super().__init__(coordinator, device)
        self._key = key
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{device.device_id}_{key}"
        if measured:
            self._attr_state_class = SensorStateClass.MEASUREMENT

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else getattr(device, self._key)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerFlowRateSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Two boiler readings shown as L/min: heating flow and the hot-water reference value."""

    _attr_device_class = SensorDeviceClass.VOLUME_FLOW_RATE
    _attr_native_unit_of_measurement = UnitOfVolumeFlowRate.LITERS_PER_MINUTE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:waves-arrow-right"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: BoilerDevice,
        key: str,
        translation_key: str,
    ) -> None:
        super().__init__(coordinator, device)
        self._key = key
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{device.device_id}_{key}"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else getattr(device, self._key)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerHeatingCirculationFlowSensor(BoilerHeatingPumpEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """The heating flow while the pump is estimated to run, and 0 while it is not."""

    _attr_translation_key = "boiler_heating_circulation_flow"
    _attr_device_class = SensorDeviceClass.VOLUME_FLOW_RATE
    _attr_native_unit_of_measurement = UnitOfVolumeFlowRate.LITERS_PER_MINUTE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:waves-arrow-right"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: BoilerDevice,
        entry: NavienSmartConfigEntry,
    ) -> None:
        super().__init__(coordinator, device, entry)
        self._attr_unique_id = f"{device.device_id}_heating_circulation_flow"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None or (running := self._pump_running) is None:
            return None
        # The boiler holds its last flow figure while stopped, so it cannot be used here.
        return device.heating_flow_rate if running else 0


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerWifiSignalSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Room-controller Wi-Fi signal. **The unit was never confirmed, so only the number is kept.**"""

    _attr_translation_key = "boiler_wifi_rssi"
    _attr_icon = "mdi:wifi"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_wifi_rssi"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.wifi_rssi


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerFaultBitsSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """``faultStatus1`` or ``faultStatus2`` as the raw number the boiler sends.

    The bits were never identified, and the app stores these fields without showing them, so
    a non-zero value is not called a fault. The boiler's fault is ``errorCode``.
    """

    _attr_icon = "mdi:numeric"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: NavienSmartCoordinator, device: BoilerDevice, index: int
    ) -> None:
        super().__init__(coordinator, device)
        self._index = index
        self._attr_translation_key = "boiler_fault_bits"
        self._attr_translation_placeholders = {"index": str(index)}
        self._attr_unique_id = f"{device.device_id}_fault_status_{index}"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None or (status := device.fault_status) is None:
            return None
        return status[self._index - 1]


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerHeatingIntensitySensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """The heating-intensity setting, shown as a raw step with no label.

    Neither the app nor the manual names the steps, and the range the server sends has a
    minimum above its maximum (min 3, max 1), so even the direction cannot be settled. Names
    can be added once the meaning is confirmed.
    """

    _attr_translation_key = "boiler_heating_intensity"
    _attr_icon = "mdi:fire"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_heating_intensity"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.heating_intensity


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerReservationSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Read the schedule setting, and only read it.

    **Never write it.** A schedule is a separate protocol that overwrites the whole timetable
    at once, so a wrong command erases the user's real schedule. Showing what is currently
    set is as far as this can safely go.
    """

    _attr_translation_key = "boiler_reservation"
    _attr_icon = "mdi:calendar-clock"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_reservation"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        enabled = [
            label
            for label, key in (
                ("주간", "programReservationUse"),
                ("빠른온수", "fastDHWReservationUse"),
            )
            if device.reservation_enabled(key)
        ]
        return ", ".join(enabled) if enabled else "없음"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        attrs: dict[str, Any] = {}
        if (schedule := device.repeat_reservation_label) is not None:
            attrs["반복 주기"] = schedule
        if (table := device.day_cycle_reservation) is not None:
            # What each position means is unknown, so the raw table is kept uninterpreted.
            attrs["24시간 예약 원문"] = table
        return attrs or None


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerHumiditySensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Indoor humidity as reported by the room controller."""

    _attr_translation_key = "boiler_indoor_humidity"
    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_indoor_humidity"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.indoor_humidity


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerModeSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """The operating-mode code, with no guess at what it means."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "boiler_operation_mode_code"
    _attr_icon = "mdi:radiator"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_operation_mode"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.operation_mode

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        # Values whose meaning is unverified do not get their own easily automated entity.
        return {
            key: device.status.get(key)
            for key in (
                "operationBusy",
                "DHWUse",
                "DHWUseSustained",
                "fastDHWUse",
                "DHWBoost",
            )
            if key in device.status
        }


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerErrorSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """The boiler's primary error code. Zero means the device reported itself healthy."""

    _attr_translation_key = "error_code"
    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_error_code"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.error_code

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        attrs: dict[str, Any] = {}
        if device.sub_error_code is not None:
            attrs["sub_error_code"] = device.sub_error_code
        # The same notation and names as the manual. A number absent from the table is omitted.
        if (label := device.error_label) is not None:
            attrs["에러코드"] = label
        if (name := device.error_name) is not None:
            attrs["이상 발생 내용"] = name
        return attrs or None


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerMonthlyGasSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """This month's cumulative boiler gas usage, as shown on the app's gas-usage screen."""

    _attr_translation_key = "boiler_monthly_gas_usage"
    _attr_icon = "mdi:meter-gas"
    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    # The total resets to zero when the month rolls over, so this is not TOTAL_INCREASING.
    _attr_state_class = SensorStateClass.TOTAL
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_monthly_gas_usage"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.gas_total_month

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def last_reset(self) -> datetime | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """When the current cycle began — midnight on the first of this month.

        ``TOTAL`` treats a cycle as finished **only when ``last_reset`` changes** (HA's
        `sensor/recorder.py`). Without exporting this, the drop to zero at the end of a month
        reads as a decrease rather than a reset, and that month falls out of the long-term
        statistics total entirely.
        """
        device = self.device
        if device is None or (start := device.gas_month_start) is None:
            return None
        return dt_util.start_of_local_day(start)

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, float] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        values = {
            "난방": device.gas_heating_month,
            "온수": device.gas_hot_water_month,
        }
        return {key: value for key, value in values.items() if value is not None} or None


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class BoilerYesterdayGasSensor(BoilerEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """The previous local day's boiler gas usage, once a fresh response arrives."""

    _attr_translation_key = "boiler_yesterday_gas_usage"
    _attr_icon = "mdi:meter-gas-outline"
    _attr_device_class = SensorDeviceClass.GAS
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_suggested_display_precision = 1

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_yesterday_gas_usage"

    def _yesterday_values(
        self,
    ) -> tuple[float | None, float | None, float | None] | None:
        device = self.device
        return None if device is None else device.gas_yesterday(dt_util.now().date())

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        values = self._yesterday_values()
        return None if values is None else values[0]

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        values = self._yesterday_values()
        if values is None or values[0] is None:
            return None
        yesterday = dt_util.now().date() - timedelta(days=1)
        attrs: dict[str, Any] = {"기준일": yesterday.isoformat()}
        if values[1] is not None:
            attrs["난방"] = values[1]
        if values[2] is not None:
            attrs["온수"] = values[2]
        return attrs

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Re-evaluate freshness at midnight without a network query. The held response has
        # no non-null row for the new day, so the reading stays unknown until a fresh one.
        self.async_on_remove(
            async_track_time_change(
                self.hass, self._async_midnight_update, hour=0, minute=0, second=0
            )
        )

    @callback
    def _async_midnight_update(self, _now: Any) -> None:
        self.async_write_ha_state()


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class NavienSmartModeSensor(NavienSmartEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """`operationMode` rendered as a human-readable name."""

    _attr_translation_key = "operating_state"
    _attr_icon = "mdi:bed"

    def __init__(self, coordinator: NavienSmartCoordinator, device: NavienDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_mode"
        # `options` is not used. It requires `device_class = ENUM`, and ENUM demands that the
        # value always be in the list. `mode_name` returns "알 수 없음(N)" for an unknown mode,
        # so the list cannot be closed — the moment Navien adds a mode, this sensor would start
        # dying with an exception.

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.mode_name

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        attrs: dict[str, Any] = {
            "operation_mode": device.operation_mode,
            "model_code": device.model_code,
            "model_type": device.model_type,
        }
        if device.heat_control is not None:
            attrs["control_unit"] = device.heat_control.unit
        if device.is_four_season:
            # The four-season cooling value scheme is unconfirmed. It is exposed as-is so it
            # can be reported back.
            attrs["four_season"] = True
            attrs["season"] = device.season
            attrs["season_name"] = device.season_name
            attrs["cooling"] = device.is_cooling
            if device.cool_control is not None:
                attrs["cool_control"] = device.cool_control.as_diagnostics()
        if device.has_sleep_mode and device.sleep_durations:
            # In minutes: 3 to 12 hours, in 30-minute increments.
            attrs["sleep_durations_minutes"] = device.sleep_durations
        if device.schedule_kinds:
            attrs["schedule_kinds"] = list(device.schedule_kinds)
        return attrs


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class NavienSmartErrorSensor(NavienSmartEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """`errorCode`. Zero means healthy."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "error_code"
    _attr_icon = "mdi:alert-circle-outline"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: NavienSmartCoordinator, device: NavienDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_error_code"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.error_code

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Attach the error name as an attribute.

        **The state stays a number.** Turning it into text would break automations already
        using the value. The names come from a table a reporter transcribed from the device
        manual, and apply only to temperature mats.
        """
        device = self.device
        if device is None:
            return None
        text = device.error_text
        return None if text is None else {"error_text": text}


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class AironeStateSensor(AironeEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """`running` rendered as a human-readable name: running, stopped, or away."""

    _attr_translation_key = "operating_state"
    _attr_icon = "mdi:air-filter"

    def __init__(self, coordinator: NavienSmartCoordinator, device: AironeDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_state"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> str | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.running_name

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        attrs: dict[str, Any] = {
            "running": device.running,
            "mode": device.mode,
            "option": device.option,
            "air_volume": device.air_volume,
            "model_code": device.model_code,
            # The state itself says this is unverified on a real device, so the user knows
            # before building an automation on it.
            "verified_on_hardware": False,
        }
        if device.odu_model_code:
            attrs["odu_model_code"] = device.odu_model_code
        if device.target_humidity is not None:
            attrs["target_humidity"] = device.target_humidity
        # Present only while auto-drying. The state text stays as the auto-dry label and the
        # number lives here — mixing it into the state would break any automation comparing
        # the string.
        if device.auto_dry_percent is not None:
            attrs["auto_dry_percent"] = device.auto_dry_percent
        return attrs


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class AironeErrorSensor(AironeEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Error code. Zero means healthy."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "error_code"
    _attr_icon = "mdi:alert-circle-outline"
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: NavienSmartCoordinator, device: AironeDevice) -> None:
        super().__init__(coordinator, device)
        self._attr_unique_id = f"{device.device_id}_error_code"

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        return None if device is None else device.error_code


class _AirSensorMixin:
    """One air-quality item, identical whether it attaches to the main unit or the air monitor.

    On a device with a separate air monitor (`_separate_monitor`, from the options) it shows the
    monitor's values only: the latest reply alone, and nothing while the monitor is disconnected.
    """

    _kind: str
    _numeric: bool
    _separate_monitor: bool
    device: AironeDevice | None
    _attr_unique_id: str | None
    _attr_translation_key: str | None
    _attr_native_unit_of_measurement: str | None
    _attr_state_class: SensorStateClass | None

    def _setup_air(
        self, device: AironeDevice, kind: str, unique_prefix: str, separate_monitor: bool
    ) -> None:
        self._kind = kind
        self._separate_monitor = separate_monitor
        self._attr_unique_id = f"{unique_prefix}_air_{kind}"
        _, unit, device_class = AIRONE_SENSOR_KINDS[kind]
        self._attr_translation_key = AIRONE_SENSOR_TRANSLATION_KEYS[kind]
        if separate_monitor and kind in AIRONE_CONTROLLER_KINDS:
            # The controller has its own sensor of this kind (`AironeControllerSensor`).
            self._attr_translation_key = f"airone_air_monitor_{kind}"

        # Whether it is numeric is decided **from the first value**. Deciding from the kind
        # alone gets it wrong: the app displays tvoc, radon and the overall index as grades,
        # which suggested there was no number, but user reports confirmed numbers do arrive.
        #
        # **There may be no value yet**, when the server left that kind out of this poll
        # (which is what happens if the air monitor drops out briefly). The kind is remembered
        # and the entity created anyway, but settling on "string" here would freeze it without
        # a unit or a device_class once the value returns — worse than a gap in history. All
        # nine kinds confirmed on real devices arrived as numbers, so numeric is assumed.
        # With a separate monitor a reply without a value is expected, so it is always numeric.
        raw = device.air_sensors.get(kind)
        self._numeric = separate_monitor or (
            as_number((raw or {}).get("value")) is not None if raw else True
        )
        if self._numeric:
            self._attr_state_class = SensorStateClass.MEASUREMENT
            if unit is not None:
                self._attr_native_unit_of_measurement = unit
            # HA uses this for icons, history graphs and unit conversion. It only fits when
            # the unit matches, so it is attached only for numeric values.
            if device_class is not None:
                self._attr_device_class = SensorDeviceClass(device_class)

    @property
    def _monitor_disconnected(self) -> bool:
        device = self.device
        return (
            self._separate_monitor
            and device is not None
            and device.air_monitor_connected is False
        )

    @property
    def _raw(self) -> dict[str, Any] | None:
        device = self.device
        if device is None:
            return None
        table = device.latest_air_sensors if self._separate_monitor else device.air_sensors
        raw = table.get(self._kind)
        return raw if isinstance(raw, dict) else None

    @property
    def native_value(self) -> float | str | None:
        raw = self._raw
        if raw is None:
            return None
        if not self._numeric:
            # With no grade available, fall back to the raw value as a string.
            return level_text(raw) or text_or_none(raw.get("value"))
        # A sensor that started numeric leaves the state empty if a string arrives. Mixing the
        # two kills a sensor carrying a `state_class` with an exception.
        return as_number(raw.get("value"))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        raw = self._raw
        if raw is None:
            return None
        attrs: dict[str, Any] = {"kind": self._kind}
        if (level := level_text(raw)) is not None:
            # Numeric sensors keep the grade too — the grade is what the app displays.
            attrs["grade"] = level
        if self._kind in AIRONE_INFERRED_UNITS:
            # This unit is a judgement call, not something taken from the app. Exposed so the
            # choice is visible from outside.
            attrs["unit_inferred"] = True
        return attrs


class AironeAirSensor(  # type: ignore[misc]  # HA entity bases share typed class attributes.
    _AirSensorMixin, AironeEntity, SensorEntity
):
    """An air-quality item, attached to the main device when there is no air monitor."""

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: AironeDevice,
        kind: str,
    ) -> None:
        super().__init__(coordinator, device)
        self._setup_air(
            device, kind, device.device_id, device.device_id in coordinator.separate_air_monitors
        )

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        return super().available and not self._monitor_disconnected


class AironeMonitorSensor(  # type: ignore[misc]  # HA entity bases share typed class attributes.
    _AirSensorMixin, AironeMonitorEntity, SensorEntity
):
    """An air-quality item, attached to the air monitor device."""

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: AironeDevice,
        monitor: dict[str, Any],
        kind: str,
    ) -> None:
        super().__init__(coordinator, device, monitor)
        self._setup_air(
            device, kind, self._monitor_id, device.device_id in coordinator.separate_air_monitors
        )

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def available(self) -> bool:  # pyright: ignore[reportIncompatibleVariableOverride]
        return super().available and not self._monitor_disconnected


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class AironeControllerSensor(AironeEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """The room controller's own temperature or humidity, beside a separate air monitor.

    The server sends it only while the monitor is disconnected, so it is unknown otherwise.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: NavienSmartCoordinator, device: AironeDevice, kind: str
    ) -> None:
        super().__init__(coordinator, device)
        _, unit, device_class = AIRONE_SENSOR_KINDS[kind]
        self._kind = kind
        self._attr_unique_id = f"{device.device_id}_controller_{kind}"
        self._attr_translation_key = f"airone_controller_{kind}"
        self._attr_native_unit_of_measurement = unit
        if device_class is not None:
            self._attr_device_class = SensorDeviceClass(device_class)

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> float | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None or device.air_monitor_connected is not False:
            return None
        return as_number(device.latest_air_sensors.get(self._kind, {}).get("value"))


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class AironeLegacySensor(AironeEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Values that only the older status frame carries.

    Only the ones whose meaning is confirmed get a name, and the values are shown raw rather
    than interpreted — the 1/2 flag scheme is unconfirmed, so they are not translated into
    on and off.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:code-braces"

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: AironeDevice,
        key: str,
        table: str | None,
    ) -> None:
        super().__init__(coordinator, device)
        self._key = key
        self._table = LEGACY_VALUE_TABLES.get(table or "")
        self._attr_unique_id = f"{device.device_id}_legacy_{key}"
        self._attr_translation_key = f"airone_legacy_{key}"
        # The unit of the filter usage time was never confirmed. Attaching "h" without knowing
        # whether it is hours or minutes would make a value that is wrong by 60x look
        # plausible. Only the number is kept.

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> Any:  # pyright: ignore[reportIncompatibleVariableOverride]
        device = self.device
        if device is None:
            return None
        value = device.legacy_extras.get(self._key)
        if self._table is None or value is None:
            return value
        # A value absent from the table is shown as its number — unknown values are not hidden.
        return self._table.get(value, value)


# Preserve the HA MRO mixing cached descriptors and dynamic properties.
class AironeFilterSensor(AironeEntity, SensorEntity):  # pyright: ignore[reportIncompatibleVariableOverride]
    """Filter life **remaining**, in percent — one per filter the outdoor unit reports.

    **The field name means the opposite of what it says.** The value comes from
    `odu.filter[i].usage.percent`, which reads like "amount used" but is the remaining life:
    87 means 87% left and 13% used. Confirmed on a real device against the Navien app display.
    """

    _attr_icon = "mdi:air-filter"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: AironeDevice,
        index: int,
    ) -> None:
        super().__init__(coordinator, device)
        self._index = index
        self._attr_unique_id = f"{device.device_id}_filter_{index}"
        # What the filter `type` means is unconfirmed, so the name carries a number rather
        # than a kind.
        count = len(device.filter_types)
        if count == 1:
            self._attr_translation_key = "airone_filter_single"
        else:
            self._attr_translation_key = "airone_filter_indexed"
            self._attr_translation_placeholders = {"index": str(index + 1)}

    @property
    def _raw(self) -> dict[str, Any] | None:
        device = self.device
        if device is None:
            return None
        filters = device.filters
        return filters[self._index] if self._index < len(filters) else None

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def native_value(self) -> int | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        raw = self._raw
        return None if raw is None else raw.get("percent")

    @property
    # HA declares a cached descriptor; retain dynamic property semantics.
    def extra_state_attributes(self) -> dict[str, Any] | None:  # pyright: ignore[reportIncompatibleVariableOverride]
        raw = self._raw
        if raw is None:
            return None
        return {
            "filter_type": raw.get("type"),
            "replace_period": raw.get("replace_period"),
        }
