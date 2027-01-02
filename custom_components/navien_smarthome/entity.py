"""Shared entity bases."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from homeassistant.components.climate.const import ATTR_HVAC_ACTION, HVACAction
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .airone import AironeDevice
from .boiler import BoilerDevice
from .const import CONF_HEATING_ENTITIES, DOMAIN, MODEL_TYPE_LABELS
from .coordinator import NavienSmartCoordinator
from .models import NavienDevice

_EntityT = TypeVar("_EntityT", bound=Entity)


def boiler_entities_as_declared(
    entry: ConfigEntry,
    coordinator: NavienSmartCoordinator,
    async_add_entities: AddConfigEntryEntitiesCallback,
    build: Callable[[BoilerDevice], Iterable[_EntityT]],
) -> list[_EntityT]:
    """Return the feature-gated boiler entities whose condition holds now, and add the rest
    as soon as their condition holds.

    The feature can arrive after setup: an NR-67D whose REST entry lost `Properties.did`
    declares it only in its MQTT answer to status/start. Each unique_id is added once and
    never removed here, so a later change in the declaration neither duplicates nor drops an
    entity. The listener belongs to the config entry and goes with it on unload.

    Every MQTT message notifies the listener, so `build` runs for a boiler only when it is new
    here or its feature declaration differs from the one last examined. `model_code` is not
    compared: one deviceId keeps its model.
    """
    added: set[str] = set()
    examined: dict[str, dict[str, Any]] = {}

    def _fresh() -> list[_EntityT]:
        fresh: list[_EntityT] = []
        for boiler in coordinator.boilers.values():
            device_id = boiler.device_id
            if device_id in examined and examined[device_id] == boiler.feature:
                continue
            examined[device_id] = dict(boiler.feature)
            for entity in build(boiler):
                unique_id = entity.unique_id
                if unique_id is not None and unique_id not in added:
                    added.add(unique_id)
                    fresh.append(entity)
        return fresh

    @callback
    def _add_late() -> None:
        if fresh := _fresh():
            async_add_entities(fresh)

    entry.async_on_unload(coordinator.async_add_listener(_add_late))
    return _fresh()


class NavienSmartEntity(CoordinatorEntity[NavienSmartCoordinator]):
    """Hold the device by `deviceId`. `deviceSeq` can change when a device is re-registered."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: NavienSmartCoordinator, device: NavienDevice) -> None:
        super().__init__(coordinator)
        self._device_id = device.device_id
        self._attr_unique_id = f"{device.device_id}"

        model = device.model_name
        if label := MODEL_TYPE_LABELS.get(device.model_type or ""):
            model = f"{model} ({label})"

        # A mat carries separate firmware for its MCU and its Wi-Fi module, but HA's
        # `DeviceInfo` has only one firmware field, so the two are joined into one line.
        #
        # The Wi-Fi firmware does not go in `hw_version`: HA labels that field "hardware",
        # so putting firmware there would state something false. The server never reports
        # a hardware revision.
        firmware = device.mcu_version
        if firmware and device.wifi_version:
            firmware = f"{firmware} (Wi-Fi {device.wifi_version})"
        elif not firmware and device.wifi_version:
            firmware = f"Wi-Fi {device.wifi_version}"

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.device_id)},
            manufacturer="경동나비엔",
            name=device.nickname,
            model=model,
            model_id=device.model_code or None,
            serial_number=device.device_id,
            sw_version=firmware,
        )

    @property
    def device(self) -> NavienDevice | None:
        return (self.coordinator.data or {}).get(self._device_id)

    @property
    def available(self) -> bool:
        device = self.device
        return super().available and device is not None and device.available


@dataclass(frozen=True, slots=True)
class AironeDeviceMetadata:
    identifiers: set[tuple[str, str]]
    manufacturer: str
    name: str
    model: str
    model_id: str | None
    serial_number: str
    sw_version: str | None


def airone_device_metadata(device: AironeDevice) -> AironeDeviceMetadata:
    """Share complete parent metadata between setup and platform entities."""
    firmware = device.rc_version
    if firmware and device.odu_version:
        firmware = f"{firmware} (실외기 {device.odu_version})"
    elif not firmware and device.odu_version:
        firmware = f"실외기 {device.odu_version}"

    return AironeDeviceMetadata(
        identifiers={(DOMAIN, device.device_id)},
        manufacturer="경동나비엔",
        name=device.nickname,
        model=device.model_name,
        model_id=device.model_code or None,
        serial_number=device.device_id,
        sw_version=firmware,
    )


def airone_device_info(device: AironeDevice) -> DeviceInfo:
    metadata = airone_device_metadata(device)
    return DeviceInfo(
        identifiers=metadata.identifiers,
        manufacturer=metadata.manufacturer,
        name=metadata.name,
        model=metadata.model,
        model_id=metadata.model_id,
        serial_number=metadata.serial_number,
        sw_version=metadata.sw_version,
    )


class AironeEntity(CoordinatorEntity[NavienSmartCoordinator]):
    """Base for Airone entities.

    Device info is built differently from a mat: the indoor unit (room controller) and the
    outdoor unit each carry firmware, so the two are joined into one line. Airone has no
    `modelType`.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: NavienSmartCoordinator, device: AironeDevice) -> None:
        super().__init__(coordinator)
        self._device_id = device.device_id
        self._attr_unique_id = f"{device.device_id}"

        self._attr_device_info = airone_device_info(device)

    @property
    def device(self) -> AironeDevice | None:
        return self.coordinator.airone.get(self._device_id)

    @property
    def available(self) -> bool:
        device = self.device
        return super().available and device is not None and device.available


class BoilerEntity(CoordinatorEntity[NavienSmartCoordinator]):
    """Base for boiler sensor and setpoint entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: NavienSmartCoordinator, device: BoilerDevice) -> None:
        super().__init__(coordinator)
        self._device_id = device.device_id
        self._attr_unique_id = device.device_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.device_id)},
            manufacturer="경동나비엔",
            name=device.nickname,
            model=device.model_name,
            model_id=device.model_code or None,
            serial_number=device.device_id,
        )

    @property
    def device(self) -> BoilerDevice | None:
        return self.coordinator.boilers.get(self._device_id)

    @property
    def available(self) -> bool:
        device = self.device
        return super().available and device is not None and device.available


class BoilerHeatingPumpEntity(BoilerEntity):
    """Base for the sensors estimated from the climate entities selected in the options.

    The boiler sends no pump state. A room thermostat's heat request opens the valve and runs
    the heating pump, so the selected entities' `hvac_action` is the evidence. They are only
    read here.
    """

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: BoilerDevice,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator, device)
        self._heating_entities: list[str] = list(
            entry.options.get(CONF_HEATING_ENTITIES, [])
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, self._heating_entities, self._async_selected_changed
            )
        )

    @callback
    def _async_selected_changed(self, _event: Any) -> None:
        self.async_write_ha_state()

    @property
    def _pump_running(self) -> bool | None:
        """The estimate: on, off, or None for unknown. Burning does not enter it."""
        device = self.device
        if device is None or not self._heating_entities:
            return None
        hot_water = device.hot_water_running
        # The heating pump does not run while hot water is in use.
        if hot_water:
            return False
        states = [self.hass.states.get(entity) for entity in self._heating_entities]
        if any(
            state is not None
            and state.attributes.get(ATTR_HVAC_ACTION) == HVACAction.HEATING
            for state in states
        ):
            return None if hot_water is None else True
        readable = all(
            state is not None
            and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)
            and state.attributes.get(ATTR_HVAC_ACTION) is not None
            for state in states
        )
        return False if readable else None


def airone_monitor_id(device_id: str, monitor: Mapping[str, Any]) -> str:
    """Return the registry identifier for a linked air monitor."""
    return str(monitor.get("deviceId") or f"{device_id}_airmonitor")


class AironeMonitorEntity(CoordinatorEntity[NavienSmartCoordinator]):
    """Base for the air monitor (the air-quality sensor unit) entities.

    It is modelled as a **separate device** from the main unit: the app registers and pairs
    it separately, and it carries its own model name and firmware. `via_device_id` records the
    relationship to the main unit.

    Its `modelCode` is below 1000 (observed: NAA-21DM = 35), but it **takes no commands**,
    so that number says nothing about the protocol generation.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: AironeDevice,
        monitor: dict[str, Any],
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device.device_id
        monitor_id = airone_monitor_id(device.device_id, monitor)
        self._monitor_id = monitor_id

        model_code = monitor.get("modelCode")
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, monitor_id)},
            manufacturer="경동나비엔",
            name=f"{device.nickname} 에어모니터",
            # Do not hard-code a model name. When the server sends only a code, show the code.
            model="에어모니터",
            model_id=str(model_code) if model_code is not None else None,
            serial_number=monitor_id,
            sw_version=monitor.get("version") or None,
            via_device_id=coordinator.airone_device_registry_ids[device.device_id],
        )

    @property
    def device(self) -> AironeDevice | None:
        return self.coordinator.airone.get(self._device_id)

    @property
    def available(self) -> bool:
        device = self.device
        return super().available and device is not None and device.available
