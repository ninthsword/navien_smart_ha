"""Navien Smart integration.

Talks straight to the servers the Navien Smart app uses. This is not an official API.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import NavienSmartApi, NavienSmartAuthError, NavienSmartError
from .ble_mat import is_mat_entry
from .ble_mat.setup import (
    async_remove_mat_entry,
    async_setup_mat_entry,
    async_unload_mat_entry,
)
from .const import CONF_HOME_SEQ, DOMAIN
from .coordinator import NavienSmartCoordinator
from .entity import airone_device_metadata, airone_monitor_id

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    # Temperature mats (`0.5C`, `1.0C`) become climate, stepped mats (`1.0L`) become select.
    # Both platforms are registered and each picks up only the devices on its own axis.
    Platform.CLIMATE,
    Platform.FAN,
    # Only the Airone target humidity uses this. Mat steps are `select` — a step is not
    # a continuous quantity.
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    # The NR-67D boiler's hot-water setpoint.
    Platform.WATER_HEATER,
]

NavienSmartConfigEntry = ConfigEntry[NavienSmartCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: NavienSmartConfigEntry) -> bool:
    """Log in with the stored credentials and stand up the coordinator."""
    if is_mat_entry(entry):
        return await async_setup_mat_entry(hass, entry)
    # Form login needs to hold cookies, so this uses its own session rather than
    # polluting the shared one.
    http = async_create_clientsession(hass)
    api = NavienSmartApi(http, entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])

    try:
        session = await api.async_login()
    except NavienSmartAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except NavienSmartError as err:
        raise ConfigEntryNotReady(str(err)) from err

    home_seq = entry.data.get(CONF_HOME_SEQ) or session.homes[0]["homeSeq"]

    coordinator = NavienSmartCoordinator(hass, entry, api, int(home_seq))
    await coordinator.async_config_entry_first_refresh()
    # Older devices never answer a status request, so seed them with the last known values.
    await coordinator.async_restore_state()

    if not coordinator.data and not coordinator.airone and not coordinator.boilers:
        _LOGGER.warning(
            "home %s 에서 지원 가능한 기기를 찾지 못했습니다. "
            "건너뛴 기기가 있으면 위 경고를 확인해 주세요.",
            home_seq,
        )

    registry = dr.async_get(hass)
    for device in coordinator.airone.values():
        metadata = airone_device_metadata(device)
        parent = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers=metadata.identifiers,
            manufacturer=metadata.manufacturer,
            name=metadata.name,
            model=metadata.model,
            model_id=metadata.model_id,
            serial_number=metadata.serial_number,
            sw_version=metadata.sw_version,
        )
        coordinator.airone_device_registry_ids[device.device_id] = parent.id

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Subscribe only once the entities exist.
    await coordinator.async_start_mqtt()
    entry.async_on_unload(coordinator.async_stop_mqtt)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: NavienSmartConfigEntry) -> bool:
    if is_mat_entry(entry):
        return await async_unload_mat_entry(hass, entry)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: NavienSmartConfigEntry) -> None:
    """Remove a Bluetooth mat's store; a cloud entry has nothing to remove here."""
    if is_mat_entry(entry):
        await async_remove_mat_entry(hass, entry)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: NavienSmartConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removal only when a loaded entry no longer reports the device."""
    if config_entry.state is not ConfigEntryState.LOADED:
        return False
    if is_mat_entry(config_entry):
        return (DOMAIN, config_entry.runtime_data.address) not in device_entry.identifiers

    coordinator = config_entry.runtime_data
    active_identifiers = {
        (DOMAIN, device_id)
        for device_id in (*coordinator.data, *coordinator.airone, *coordinator.boilers)
    }
    active_identifiers.update(
        (DOMAIN, airone_monitor_id(airone.device_id, monitor))
        for airone in coordinator.airone.values()
        for monitor in airone.air_monitors
    )
    return active_identifiers.isdisjoint(device_entry.identifiers)
