"""The option 별도 공기질측정기 사용 and the rules it switches on.

Everything below the API client is real: the coordinator polls, rebuilds its devices and
restores the remembered kinds, so a reload starts from fresh device objects.

Owner decisions pinned here: 2026-11-18 (monitor values only while the monitor is connected,
the controller's own sensors, the alert at once) and 2026-12-30 (only on a device switched on
in the options; entity ids stay).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from custom_components.navien_smarthome.api import NavienSmartError
from custom_components.navien_smarthome.coordinator import NavienSmartCoordinator
from custom_components.navien_smarthome.diagnostics import (
    async_get_config_entry_diagnostics,
)

from ._ha_compat import MockConfigEntry
from .devices import make_airone

OPTION = "separate_air_monitors"
HEATING = "heating_entities"
STORE_KEY = "navien_smarthome.airone_state"
FIRST = "AIRONE001"
SECOND = "AIRONE002"
MONITOR = "MONITOR001"
UNAVAILABLE = "unavailable"
UNKNOWN = "unknown"

# What the live experiment of 2026-11-18 showed, with synthetic numbers.
MONITOR_ON = [
    {"type": "temperature", "value": "23.5", "level": 1},
    {"type": "humidity", "value": "41", "level": 1},
    {"type": "pm1Dot0", "value": "2", "level": 1},
    {"type": "pm2Dot5", "value": "0", "level": 1},
    {"type": "pm10", "value": "5", "level": 1},
    {"type": "co2", "value": "605", "level": 2},
    {"type": "tvoc", "value": "70", "level": 1},
    {"type": "radon", "value": "8", "level": 1},
    {"type": "total", "value": "82", "level": 1},
]
MONITOR_OFF = [
    {"type": "temperature", "value": "12", "level": 1},
    {"type": "humidity", "value": "72", "level": 1},
]
MONITOR_VALUES = {
    "temperature": "23.5",
    "humidity": "41.0",
    "pm1Dot0": "2.0",
    "pm2Dot5": "0.0",
    "pm10": "5.0",
    "co2": "605.0",
    "tvoc": "70.0",
    "radon": "8.0",
    "total": "82.0",
}


class Cloud:
    """The Navien server as the API client sees it."""

    def __init__(self) -> None:
        self.devices: list[dict[str, Any]] = [airone_raw(FIRST, 2)]
        self.replies: dict[int, Any] = {}
        self.asked: list[int] = []

    async def get_devices(self, _home_seq: int) -> list[dict[str, Any]]:
        return deepcopy(self.devices)

    async def get_air_sensor(self, _home_seq: int, device_seq: int) -> Any:
        self.asked.append(device_seq)
        reply = self.replies.get(device_seq, [])
        if isinstance(reply, Exception):
            raise reply
        return deepcopy(reply)


def airone_raw(
    device_id: str,
    seq: int,
    *,
    monitor: str | None = None,
    sensors: list[str] | None = None,
) -> dict[str, Any]:
    raw = deepcopy(make_airone().raw)
    raw["deviceId"] = device_id
    raw["deviceSeq"] = seq
    raw["Properties"]["nickName"] = f"환기 {seq}"
    reported = raw["Properties"]["data"]["did"]["reported"]
    reported["roomController"]["sensor"] = ["co2"] if sensors is None else sensors
    if monitor is not None:
        reported["airMonitor"] = [{"deviceId": monitor, "modelCode": 35}]
    return raw


@pytest.fixture
async def cloud(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> AsyncIterator[Cloud]:
    fake = Cloud()
    api = "custom_components.navien_smarthome.NavienSmartApi"
    with (
        patch(f"{api}.async_login", new=AsyncMock()),
        patch(f"{api}.async_get_devices", new=AsyncMock(side_effect=fake.get_devices)),
        patch(
            f"{api}.async_get_air_sensor", new=AsyncMock(side_effect=fake.get_air_sensor)
        ),
        patch.object(NavienSmartCoordinator, "async_start_mqtt", new=AsyncMock()),
        patch.object(NavienSmartCoordinator, "async_stop_mqtt", new=AsyncMock()),
    ):
        yield fake
        if config_entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(config_entry.entry_id)
            await hass.async_block_till_done()


def switch_on(hass: HomeAssistant, entry: MockConfigEntry, *device_ids: str) -> None:
    hass.config_entries.async_update_entry(entry, options={OPTION: list(device_ids)})


async def start(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.config.language = "ko"
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def poll(
    hass: HomeAssistant, entry: MockConfigEntry, cloud: Cloud, reply: Any, seq: int = 2
) -> None:
    """Run one real poll, which rebuilds every device object."""
    cloud.replies[seq] = reply
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


def entity_of(hass: HomeAssistant, unique_id: str, platform: str = "sensor") -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, "navien_smarthome", unique_id)


def state_of(hass: HomeAssistant, unique_id: str, platform: str = "sensor") -> State:
    entity_id = entity_of(hass, unique_id, platform)
    assert entity_id is not None, unique_id
    state = hass.states.get(entity_id)
    assert state is not None, unique_id
    return state


def alert(hass: HomeAssistant, device_id: str = FIRST) -> State:
    return state_of(hass, f"{device_id}_air_data_missing", "binary_sensor")


def values(hass: HomeAssistant, *unique_ids: str) -> list[str]:
    return [state_of(hass, unique_id).state for unique_id in unique_ids]


def controller(hass: HomeAssistant, device_id: str = FIRST) -> list[str]:
    return values(
        hass, f"{device_id}_controller_temperature", f"{device_id}_controller_humidity"
    )


# The options form


async def open_form(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[Any, dict[str, Any]]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "init"
    schema: Any = result.get("data_schema")
    return result, {str(key): (key, value) for key, value in schema.schema.items()}


async def save(
    hass: HomeAssistant, entry: MockConfigEntry, data: dict[str, Any]
) -> int:
    """Submit the form and return how many reloads it caused."""
    result, _fields = await open_form(hass, entry)
    with patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    ) as reload:
        result = await hass.config_entries.options.async_configure(result["flow_id"], data)
        await hass.async_block_till_done()
    assert result.get("type") is FlowResultType.CREATE_ENTRY
    return reload.call_count


async def test_form_offers_the_airones_and_preselects_the_chosen_2026_12_30(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud
) -> None:
    cloud.devices.append(airone_raw(SECOND, 3))
    switch_on(hass, config_entry, "GONE", SECOND)
    await start(hass, config_entry)

    _result, fields = await open_form(hass, config_entry)

    assert list(fields) == [HEATING, OPTION]
    key, selector = fields[OPTION]
    assert key.description == {"suggested_value": [SECOND]}
    assert selector.config["multiple"] is True
    assert selector.config["options"] == [
        {"value": FIRST, "label": "환기 2 (NRT-20D)"},
        {"value": SECOND, "label": "환기 3 (NRT-20D)"},
    ]


@pytest.mark.parametrize(
    ("before", "submitted", "after"),
    [
        ({}, {OPTION: [FIRST]}, {HEATING: [], OPTION: [FIRST]}),
        (
            {HEATING: ["climate.a"]},
            {HEATING: ["climate.a"], OPTION: [FIRST]},
            {HEATING: ["climate.a"], OPTION: [FIRST]},
        ),
        (
            {HEATING: ["climate.a"], OPTION: [FIRST]},
            {HEATING: ["climate.b"], OPTION: [FIRST]},
            {HEATING: ["climate.b"], OPTION: [FIRST]},
        ),
        (
            {HEATING: ["climate.a"], OPTION: [FIRST]},
            {OPTION: [FIRST]},
            {HEATING: [], OPTION: [FIRST]},
        ),
        (
            {HEATING: ["climate.a"], OPTION: [FIRST]},
            {HEATING: ["climate.a"]},
            {HEATING: ["climate.a"], OPTION: []},
        ),
        (
            {HEATING: [], OPTION: [FIRST, "GONE"]},
            {OPTION: []},
            {HEATING: [], OPTION: ["GONE"]},
        ),
        (
            {HEATING: [], OPTION: ["GONE"]},
            {OPTION: [FIRST]},
            {HEATING: [], OPTION: ["GONE", FIRST]},
        ),
    ],
    ids=[
        "first-choice",
        "keeps-heating",
        "heating-change-keeps-choice",
        "heating-clear-keeps-choice",
        "omitted-clears",
        "clear-keeps-unoffered",
        "choice-keeps-unoffered",
    ],
)
async def test_form_saves_each_setting_without_losing_the_other(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: Cloud,
    before: dict[str, Any],
    submitted: dict[str, Any],
    after: dict[str, Any],
) -> None:
    hass.config_entries.async_update_entry(config_entry, options=before)
    await start(hass, config_entry)

    assert await save(hass, config_entry, submitted) == 1

    assert dict(config_entry.options) == after


async def test_untouched_form_adds_no_key_and_an_unchanged_save_does_not_reload(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud
) -> None:
    await start(hass, config_entry)

    # The heating list is written as before, even when empty.
    assert await save(hass, config_entry, {}) == 1
    assert dict(config_entry.options) == {HEATING: []}
    assert await save(hass, config_entry, {}) == 0
    assert dict(config_entry.options) == {HEATING: []}

    stored = {HEATING: [], OPTION: [FIRST, "GONE"]}
    hass.config_entries.async_update_entry(config_entry, options=stored)
    await hass.async_block_till_done()
    assert await save(hass, config_entry, {HEATING: [], OPTION: [FIRST]}) == 0
    assert dict(config_entry.options) == stored


@pytest.mark.parametrize("loaded", [True, False], ids=["no-airone", "not-loaded"])
async def test_form_without_the_selection_keeps_the_stored_choice(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud, loaded: bool
) -> None:
    switch_on(hass, config_entry, FIRST)
    if loaded:
        cloud.devices = []
    await start(hass, config_entry)
    if not loaded:
        assert await hass.config_entries.async_unload(config_entry.entry_id)

    _result, fields = await open_form(hass, config_entry)
    assert list(fields) == [HEATING]
    await save(hass, config_entry, {HEATING: ["climate.a"]})

    assert dict(config_entry.options) == {HEATING: ["climate.a"], OPTION: [FIRST]}


# The rules on a device switched on


@pytest.fixture(params=[None, MONITOR], ids=["main-card", "monitor-card"])
def card(request: pytest.FixtureRequest, cloud: Cloud) -> str:
    """Put the air-quality entities on either card; return their unique id prefix."""
    cloud.devices = [airone_raw(FIRST, 2, monitor=request.param)]
    return request.param or FIRST


async def test_monitor_values_follow_the_link_2026_11_18(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud, card: str
) -> None:
    """Every kind: the monitor's value while connected, unavailable while disconnected."""
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_ON
    await start(hass, config_entry)

    ids = {kind: f"{card}_air_{kind}" for kind in MONITOR_VALUES}
    assert {kind: state_of(hass, uid).state for kind, uid in ids.items()} == MONITOR_VALUES
    assert controller(hass) == [UNKNOWN, UNKNOWN]
    assert alert(hass).state == "off"
    entity_ids = {uid: entity_of(hass, uid) for uid in ids.values()}

    await poll(hass, config_entry, cloud, MONITOR_OFF)
    assert values(hass, *ids.values()) == [UNAVAILABLE] * 9
    assert controller(hass) == ["12.0", "72.0"]
    assert alert(hass).state == "on"
    assert alert(hass).attributes["받고 있는 항목"] == ["온도", "습도"]
    assert alert(hass).attributes["빠진 항목"] == [
        "극초미세먼지", "초미세먼지", "미세먼지", "이산화탄소",
        "휘발성유기화합물", "라돈", "통합공기질",
    ]
    attrs = alert(hass).attributes
    device = config_entry.runtime_data.airone[FIRST]
    assert attrs["마지막 값 변경 시각"] == device.air_sensor_changed_utc.isoformat()
    assert "같은 값 반복 조회" not in attrs
    assert "마지막으로 값이 바뀐 뒤(초)" not in attrs

    await poll(hass, config_entry, cloud, MONITOR_ON)
    assert {kind: state_of(hass, uid).state for kind, uid in ids.items()} == MONITOR_VALUES
    assert controller(hass) == [UNKNOWN, UNKNOWN]
    assert alert(hass).state == "off"
    assert {uid: entity_of(hass, uid) for uid in ids.values()} == entity_ids


async def test_connected_without_a_value_is_unknown_2026_11_18(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud, card: str
) -> None:
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_ON
    await start(hass, config_entry)

    await poll(
        hass,
        config_entry,
        cloud,
        [
            {"type": "co2", "value": "700", "level": 3},
            {"type": "humidity", "value": None, "level": 2},
            {"type": "pm10", "value": "점검", "level": 1},
        ],
    )

    co2 = state_of(hass, f"{card}_air_co2")
    assert (co2.state, co2.attributes["kind"], co2.attributes["grade"]) == (
        "700.0", "co2", "나쁨",
    )
    assert values(
        hass, f"{card}_air_temperature", f"{card}_air_humidity", f"{card}_air_pm10"
    ) == [UNKNOWN] * 3
    # The grade is the latest reply's, and a kind outside that reply shows none.
    assert state_of(hass, f"{card}_air_humidity").attributes["grade"] == "보통"
    assert "grade" not in state_of(hass, f"{card}_air_temperature").attributes
    assert controller(hass) == [UNKNOWN, UNKNOWN]
    assert alert(hass).state == "on"
    assert alert(hass).attributes["받고 있는 항목"] == ["미세먼지", "이산화탄소", "습도"]
    assert "온도" in alert(hass).attributes["빠진 항목"]


async def test_one_other_kind_alone_means_connected(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud
) -> None:
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = [{"type": "CarbonDioxide", "value": "0"}]
    await start(hass, config_entry)

    assert values(hass, f"{FIRST}_air_co2") == ["0.0"]
    assert controller(hass) == [UNKNOWN, UNKNOWN]
    assert alert(hass).state == "off"


async def test_names_and_metadata(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud, card: str
) -> None:
    """Two names change; units, classes and the other names do not."""
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_ON
    await start(hass, config_entry)

    registry = er.async_get(hass)
    names = {}
    for kind in MONITOR_VALUES:
        item = registry.async_get(entity_of(hass, f"{card}_air_{kind}") or "")
        assert item is not None
        names[kind] = item.original_name
    assert names == {
        "temperature": "공기질측정기 온도",
        "humidity": "공기질측정기 습도",
        "pm1Dot0": "극초미세먼지",
        "pm2Dot5": "초미세먼지",
        "pm10": "미세먼지",
        "co2": "이산화탄소",
        "tvoc": "휘발성유기화합물",
        "radon": "라돈",
        "total": "통합공기질",
    }

    main_card = registry.async_get(entity_of(hass, f"{FIRST}_error_code") or "")
    assert main_card is not None
    for kind, name, unit in (
        ("temperature", "제어기 온도", "°C"),
        ("humidity", "제어기 습도", "%"),
    ):
        item = registry.async_get(entity_of(hass, f"{FIRST}_controller_{kind}") or "")
        assert item is not None
        assert item.original_name == name
        assert item.device_id == main_card.device_id
        for unique_id in (f"{FIRST}_controller_{kind}", f"{card}_air_{kind}"):
            attributes = state_of(hass, unique_id).attributes
            assert attributes["unit_of_measurement"] == unit
            assert attributes["device_class"] == kind
            assert attributes["state_class"] == "measurement"


async def test_first_record_without_a_number_stays_numeric(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud, card: str
) -> None:
    """A null value with a grade is unknown, not the grade, and the next number shows."""
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = [
        {"type": "temperature", "value": None, "level": 1},
        {"type": "co2", "value": "605", "level": 1},
    ]
    await start(hass, config_entry)

    state = state_of(hass, f"{card}_air_temperature")
    assert state.state == UNKNOWN
    assert state.attributes["unit_of_measurement"] == "°C"
    assert state.attributes["device_class"] == "temperature"
    assert state.attributes["state_class"] == "measurement"

    await poll(hass, config_entry, cloud, MONITOR_ON)
    assert values(hass, f"{card}_air_temperature") == ["23.5"]


async def test_kind_added_after_setup_follows_the_same_rules(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud, card: str
) -> None:
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_OFF
    await start(hass, config_entry)
    assert entity_of(hass, f"{card}_air_co2") is None
    # Nothing is missing from what was ever seen, yet the monitor is off.
    assert alert(hass).state == "on"
    assert alert(hass).attributes["빠진 항목"] == []

    await poll(hass, config_entry, cloud, MONITOR_ON)
    assert values(hass, f"{card}_air_co2", f"{card}_air_temperature") == ["605.0", "23.5"]

    await poll(hass, config_entry, cloud, MONITOR_OFF)
    assert values(hass, f"{card}_air_co2") == [UNAVAILABLE]


@pytest.mark.parametrize(
    "reply",
    [[], [{"type": "mystery", "value": "1"}], NavienSmartError("synthetic")],
    ids=["empty", "unrecognised", "failed"],
)
async def test_a_reply_that_says_nothing_keeps_the_link(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud, reply: Any
) -> None:
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_ON
    await start(hass, config_entry)

    await poll(hass, config_entry, cloud, reply)
    assert values(hass, f"{FIRST}_air_temperature") == ["23.5"]
    assert alert(hass).state == "off"

    await poll(hass, config_entry, cloud, MONITOR_OFF)
    await poll(hass, config_entry, cloud, reply)
    assert values(hass, f"{FIRST}_air_temperature") == [UNAVAILABLE]
    assert controller(hass) == ["12.0", "72.0"]
    assert alert(hass).state == "on"
    assert cloud.asked == [2, 2, 2, 2]


# Reload, offline and a failed poll


def remember_all_kinds(hass_storage: dict[str, Any]) -> None:
    hass_storage[STORE_KEY] = {
        "version": 1,
        "key": STORE_KEY,
        "data": {FIRST: {"air_kinds": list(MONITOR_VALUES)}},
    }


@pytest.mark.parametrize("reply", [[], NavienSmartError("synthetic")], ids=["empty", "failed"])
async def test_start_without_a_reply_is_unknown_and_recovers(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: Cloud,
    card: str,
    hass_storage: dict[str, Any],
    reply: Any,
) -> None:
    remember_all_kinds(hass_storage)
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = reply
    await start(hass, config_entry)

    ids = [f"{card}_air_{kind}" for kind in MONITOR_VALUES]
    assert values(hass, *ids) == [UNKNOWN] * 9
    assert controller(hass) == [UNKNOWN, UNKNOWN]
    assert alert(hass).state == UNKNOWN
    assert "빠진 항목" not in alert(hass).attributes
    assert "받고 있는 항목" not in alert(hass).attributes
    assert "마지막 값 변경 시각" not in alert(hass).attributes
    assert "같은 값 반복 조회" not in alert(hass).attributes

    await poll(hass, config_entry, cloud, MONITOR_ON)
    assert values(hass, *ids) == list(MONITOR_VALUES.values())
    assert alert(hass).state == "off"


@pytest.mark.parametrize("reply", [MONITOR_OFF, [], NavienSmartError("synthetic")],
                         ids=["disconnected", "empty", "failed"])
async def test_reload_judges_the_link_from_its_own_first_reply(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: Cloud,
    hass_storage: dict[str, Any],
    reply: Any,
) -> None:
    """The latest reply is not stored: nothing of the time before the reload shows."""
    remember_all_kinds(hass_storage)
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_ON
    await start(hass, config_entry)
    assert values(hass, f"{FIRST}_air_co2") == ["605.0"]
    old = config_entry.runtime_data.airone[FIRST]

    cloud.replies[2] = reply
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.runtime_data.airone[FIRST] is not old
    disconnected = reply is MONITOR_OFF
    ids = [f"{FIRST}_air_{kind}" for kind in MONITOR_VALUES]
    assert values(hass, *ids) == [UNAVAILABLE if disconnected else UNKNOWN] * 9
    assert controller(hass) == (["12.0", "72.0"] if disconnected else [UNKNOWN, UNKNOWN])
    assert alert(hass).state == ("on" if disconnected else UNKNOWN)

    await poll(hass, config_entry, cloud, MONITOR_ON)
    assert values(hass, *ids) == list(MONITOR_VALUES.values())
    assert controller(hass) == [UNKNOWN, UNKNOWN]
    assert alert(hass).state == "off"


@pytest.mark.parametrize("failure", ["offline", "failed-poll"])
@pytest.mark.parametrize("reply", [MONITOR_ON, MONITOR_OFF], ids=["connected", "disconnected"])
async def test_offline_or_failed_poll_is_unavailable_and_recovers(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    cloud: Cloud,
    failure: str,
    reply: list[dict[str, Any]],
) -> None:
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_ON
    await start(hass, config_entry)
    await poll(hass, config_entry, cloud, reply)
    asked = list(cloud.asked)
    ids = [f"{FIRST}_air_{kind}" for kind in MONITOR_VALUES]
    before = (values(hass, *ids), controller(hass), alert(hass).state)

    working = cloud.devices
    if failure == "offline":
        cloud.devices = [{**working[0], "connected": False}]
        await poll(hass, config_entry, cloud, MONITOR_ON)
    else:
        api = config_entry.runtime_data.api
        with patch.object(
            api, "async_get_devices", new=AsyncMock(side_effect=NavienSmartError("synthetic"))
        ):
            await poll(hass, config_entry, cloud, MONITOR_ON)
    assert cloud.asked == asked
    assert values(hass, *ids) == [UNAVAILABLE] * 9
    assert controller(hass) == [UNAVAILABLE, UNAVAILABLE]
    assert alert(hass).state == UNAVAILABLE

    # The device is back but its query says nothing: the last judged link still holds.
    cloud.devices = working
    await poll(hass, config_entry, cloud, [])
    assert (values(hass, *ids), controller(hass), alert(hass).state) == before


async def test_device_declaring_no_sensors_at_setup_still_gets_the_alert(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud
) -> None:
    """It is not asked, as before; the alert waits for the first reply."""
    cloud.devices = [airone_raw(FIRST, 2, sensors=[]), airone_raw(SECOND, 3, sensors=[])]
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_ON
    await start(hass, config_entry)

    assert cloud.asked == []
    assert alert(hass).state == UNKNOWN
    assert controller(hass) == [UNKNOWN, UNKNOWN]
    assert entity_of(hass, f"{SECOND}_air_data_missing", "binary_sensor") is None

    cloud.devices[0] = airone_raw(FIRST, 2, monitor=MONITOR, sensors=[])
    await poll(hass, config_entry, cloud, MONITOR_ON)
    assert cloud.asked == [2]
    assert alert(hass).state == "off"
    assert values(hass, f"{MONITOR}_air_co2") == ["605.0"]
    await poll(hass, config_entry, cloud, MONITOR_OFF)
    assert alert(hass).state == "on"


# A device not switched on


async def assert_unselected_rules(
    hass: HomeAssistant, entry: MockConfigEntry, cloud: Cloud, device_id: str, seq: int
) -> None:
    """Today's behaviour: merged values, today's names, an alert that stays off."""
    await poll(hass, entry, cloud, MONITOR_ON, seq)
    await poll(hass, entry, cloud, MONITOR_OFF, seq)
    assert values(
        hass, f"{device_id}_air_temperature", f"{device_id}_air_humidity", f"{device_id}_air_co2"
    ) == ["12.0", "72.0", "605.0"]
    assert state_of(hass, f"{device_id}_air_co2").attributes["grade"] == "보통"
    registry = er.async_get(hass)
    for kind, name in (("temperature", "온도"), ("humidity", "습도")):
        item = registry.async_get(entity_of(hass, f"{device_id}_air_{kind}") or "")
        assert item is not None and item.original_name == name
        assert entity_of(hass, f"{device_id}_controller_{kind}") is None
    assert alert(hass, device_id).state == "off"
    assert alert(hass, device_id).attributes["빠진 항목"] == []
    assert len(alert(hass, device_id).attributes["받고 있는 항목"]) == 9


@pytest.mark.parametrize(
    "options",
    [{}, {OPTION: []}, {OPTION: FIRST}, {OPTION: {FIRST: True}}, {OPTION: None}, {OPTION: [7]}],
    ids=["absent", "empty", "text", "mapping", "null", "number"],
)
async def test_device_not_switched_on_behaves_as_before_2026_12_30(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud, options: dict[str, Any]
) -> None:
    hass.config_entries.async_update_entry(config_entry, options=options)
    cloud.replies[2] = [
        {"type": "tvoc", "value": None, "level": 1},
        {"type": "co2", "value": "600"},
    ]
    await start(hass, config_entry)
    # Without the option the first record still decides that this one shows the grade.
    assert values(hass, f"{FIRST}_air_tvoc") == ["좋음"]

    await assert_unselected_rules(hass, config_entry, cloud, FIRST, 2)


async def test_only_the_selected_of_two_airones_changes_2026_12_30(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud
) -> None:
    """Through saving the option, the reload it causes, and switching it off again."""
    cloud.devices = [airone_raw(FIRST, 2), airone_raw(SECOND, 3)]
    cloud.replies = {2: MONITOR_ON, 3: MONITOR_ON}
    await start(hass, config_entry)
    unique_ids = [f"{FIRST}_air_{kind}" for kind in MONITOR_VALUES]
    entity_ids = [entity_of(hass, uid) for uid in unique_ids]
    assert None not in entity_ids
    assert entity_of(hass, f"{FIRST}_controller_temperature") is None

    assert await save(hass, config_entry, {OPTION: [FIRST]}) == 1

    await poll(hass, config_entry, cloud, MONITOR_OFF)
    assert values(hass, *unique_ids) == [UNAVAILABLE] * 9
    assert controller(hass) == ["12.0", "72.0"]
    assert alert(hass).state == "on"
    assert [entity_of(hass, uid) for uid in unique_ids] == entity_ids
    renamed = er.async_get(hass).async_get(entity_of(hass, f"{FIRST}_air_temperature") or "")
    assert renamed is not None and renamed.original_name == "공기질측정기 온도"
    await assert_unselected_rules(hass, config_entry, cloud, SECOND, 3)

    views = (await async_get_config_entry_diagnostics(hass, config_entry))["airone_entities"]
    added = [
        {key: view[key] for key in (
            "separate_air_monitor", "air_monitor_link", "air_sensor_kinds_latest")}
        for view in views
    ]
    assert added == [
        {
            "separate_air_monitor": selected,
            "air_monitor_link": "disconnected",
            "air_sensor_kinds_latest": ["temperature", "humidity"],
        }
        for selected in (True, False)
    ]

    # Switched off: the controller sensors leave the registry, the rest returns as it was.
    assert await save(hass, config_entry, {}) == 1
    assert config_entry.options[OPTION] == []
    assert entity_of(hass, f"{FIRST}_controller_temperature") is None
    assert entity_of(hass, f"{FIRST}_controller_humidity") is None
    assert [entity_of(hass, uid) for uid in unique_ids] == entity_ids
    await assert_unselected_rules(hass, config_entry, cloud, FIRST, 2)


async def test_controller_entries_of_an_absent_device_stay(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud
) -> None:
    """Only a device present at setup is cleaned up."""
    cloud.devices = [airone_raw(FIRST, 2), airone_raw(SECOND, 3)]
    switch_on(hass, config_entry, FIRST, SECOND)
    await start(hass, config_entry)

    cloud.devices = [airone_raw(FIRST, 2)]
    switch_on(hass, config_entry)
    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()

    assert entity_of(hass, f"{FIRST}_controller_temperature") is None
    assert entity_of(hass, f"{SECOND}_controller_temperature") is not None


async def test_diagnostics_link_words(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud
) -> None:
    switch_on(hass, config_entry, FIRST)
    await start(hass, config_entry)

    async def view() -> list[Any]:
        result = await async_get_config_entry_diagnostics(hass, config_entry)
        assert OPTION not in result
        item = result["airone_entities"][0]
        return [item["air_monitor_link"], item["air_sensor_kinds_latest"]]

    assert await view() == ["unknown", []]
    await poll(hass, config_entry, cloud, [{"type": "co2", "value": "605"}])
    assert await view() == ["connected", ["co2"]]


async def test_only_changed_air_values_update_alert(
    hass: HomeAssistant, config_entry: MockConfigEntry, cloud: Cloud
) -> None:
    switch_on(hass, config_entry, FIRST)
    cloud.replies[2] = MONITOR_ON
    await start(hass, config_entry)
    changes = []
    remove = async_track_state_change_event(hass, alert(hass).entity_id, changes.append)
    try:
        for _ in range(2):
            await poll(hass, config_entry, cloud, MONITOR_ON)
        assert not changes
        diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
        view = diagnostics["airone_entities"][0]
        assert view["air_sensor_changed_seconds_ago"] >= 0
        assert view["air_sensor_unchanged_reads"] == 2
        changed = deepcopy(MONITOR_ON)
        changed[0]["value"] = "24"
        await poll(hass, config_entry, cloud, changed)
        assert len(changes) == 1
    finally:
        remove()
