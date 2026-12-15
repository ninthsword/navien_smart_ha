# pyright: reportMissingImports=false
"""Compatibility imports for official pytest-homeassistant and legacy plugin."""

from __future__ import annotations

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )
    from pytest_homeassistant.components.recorder.common import (
        async_recorder_block_till_done,
    )
except ImportError:  # pragma: no cover - legacy HA 2026.8-2026.10 compatibility
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_recorder_block_till_done,
    )

__all__ = [
    "MockConfigEntry",
    "async_fire_time_changed",
    "async_recorder_block_till_done",
]
