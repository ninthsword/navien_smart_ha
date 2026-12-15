"""Compatibility imports for official pytest-homeassistant and legacy plugin."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    class MockConfigEntry(ConfigEntry[Any]):
        """Typed stub shared across legacy and official pytest-homeassistant."""

        def __init__(self, *args: Any, **kwargs: Any) -> None: ...
        def add_to_hass(self, hass: Any) -> None: ...

    def async_fire_time_changed(*args: Any, **kwargs: Any) -> None: ...
    async def async_recorder_block_till_done(*args: Any, **kwargs: Any) -> None: ...
else:
    def _load(subpath: str) -> Any:
        for prefix in ("pytest_homeassistant", "pytest_homeassistant_custom_component"):
            try:
                return importlib.import_module(f"{prefix}.{subpath}")
            except ImportError:
                continue
        raise ImportError(
            f"Could not import {subpath} from pytest_homeassistant or pytest_homeassistant_custom_component"
        )

    _common = _load("common")
    _recorder_common = _load("components.recorder.common")

    MockConfigEntry = _common.MockConfigEntry
    async_fire_time_changed = _common.async_fire_time_changed
    async_recorder_block_till_done = _recorder_common.async_recorder_block_till_done

__all__ = [
    "MockConfigEntry",
    "async_fire_time_changed",
    "async_recorder_block_till_done",
]
