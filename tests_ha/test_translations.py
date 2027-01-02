"""Registry names and identifiers across integration languages."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.navien_smarthome.ble_mat import connection
from custom_components.navien_smarthome.boiler import BOILER_RESERVATION_FEATURES
from custom_components.navien_smarthome.climate import (
    NavienBoilerThermostat,
    NavienSmartThermostat,
)
from custom_components.navien_smarthome.const import (
    AIRONE_SENSOR_KINDS,
    CONF_SEPARATE_AIR_MONITORS,
    DOMAIN,
)

from ._ha_compat import MockConfigEntry
from .devices import make_airone, make_boiler, make_mat
from .test_ble_mat import FakeMat, setup_mat
from .test_ble_mat import mat as mat


@pytest.fixture
def devices(hass: HomeAssistant, config_entry: MockConfigEntry, variant: str, language: str):
    hass.config.language = language
    cloud = make_mat()
    if "single" in variant:
        cloud.zone_names = {"single": "난방"}
    if "custom" in variant:
        cloud.zone_names = {"left": "Sky", "right": "Sea"}
    if "level" in variant:
        assert cloud.heat_control
        cloud.heat_control = replace(cloud.heat_control, unit="1.0L", range_min=1, range_max=9)
    if variant not in ("double", "single"):
        return cloud, None, None
    if variant == "double":
        cloud.has_beep = True
        cloud.cool_control = cloud.heat_control
    air = make_airone()
    air.remember_sensor_kinds(list(AIRONE_SENSOR_KINDS))
    if variant == "single":
        air.model_code = "8"
        air.filter_types = (1, 2)
        return cloud, air, None
    hass.config_entries.async_update_entry(
        config_entry, options={CONF_SEPARATE_AIR_MONITORS: [air.device_id]}
    )
    air.modes = (replace(air.modes[0], option=1, configurable=True),)
    air.modes += (replace(air.modes[0], mode=9, humidity_min=30, humidity_max=70),)
    boiler = make_boiler()
    boiler.feature = {
        **boiler.feature,
        **dict.fromkeys(
            (
                *BOILER_RESERVATION_FEATURES,
                "heatingIntensityUse",
                "fastDHWUse",
                "smartFastDHWUse",
                "DHWBoostUse",
            ),
            2,
        ),
    }
    return cloud, air, boiler


ROOT = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
STRINGS = json.loads((ROOT / "strings.json").read_text())
KOREAN = json.loads((ROOT / "translations/ko.json").read_text())

# Registry identity -> translation key, original Korean name, English name.
COMMON = {
    "binary_sensor.AABBCCDDEEFF_high_temp_warning": (
        "mat_high_temp_warning",
        "고온경고",
        "High temperature warning",
    ),
    "binary_sensor.AABBCCDDEEFF_problem": ("error", "오류", "Error"),
    "sensor.AABBCCDDEEFF_error_code": ("error_code", "오류 코드", "Error code"),
    "sensor.AABBCCDDEEFF_mode": ("operating_state", "운전상태", "Operating state"),
    "switch.AABBCCDDEEFF_child_lock": ("child_lock", "조작 잠금", "Control lock"),
    "switch.AABBCCDDEEFF_power": (None, None, None),
}
AIRONE = {
    "binary_sensor.AIRONE001_air_data_missing": (
        "airone_air_data_missing",
        "공기질 자료 끊김",
        "Air quality data missing",
    ),
    "binary_sensor.AIRONE001_problem": ("error", "오류", "Error"),
    "fan.AIRONE001_fan_control": ("airone_fan_control", "팬", "Fan control"),
    "select.AIRONE001_mode": ("airone_mode", "운전모드", "Mode"),
    "sensor.AIRONE001_air_co2": ("airone_air_co2", "이산화탄소", "Carbon dioxide"),
    "sensor.AIRONE001_air_pm10": ("airone_air_pm10", "미세먼지", "PM10"),
    "sensor.AIRONE001_air_pm1Dot0": ("airone_air_pm1", "극초미세먼지", "PM1.0"),
    "sensor.AIRONE001_air_pm2Dot5": ("airone_air_pm25", "초미세먼지", "PM2.5"),
    "sensor.AIRONE001_air_radon": ("airone_air_radon", "라돈", "Radon"),
    "sensor.AIRONE001_air_total": ("airone_air_total", "통합공기질", "Overall air quality"),
    "sensor.AIRONE001_air_tvoc": ("airone_air_tvoc", "휘발성유기화합물", "VOCs"),
    "sensor.AIRONE001_error_code": ("error_code", "오류 코드", "Error code"),
    "sensor.AIRONE001_state": ("operating_state", "운전상태", "Operating state"),
    "switch.AIRONE001_power": (None, None, None),
}
VARIANTS = {
    "double": {
        **AIRONE,
        "select.AIRONE001_fan": ("airone_fan", "풍량", "Fan"),
        "binary_sensor.0011223344556272_heating_pump_running": (
            "boiler_heating_pump_running",
            "난방 펌프 가동",
            "Heating pump running",
        ),
        "binary_sensor.0011223344556272_hot_water_running": (
            "boiler_hot_water_running",
            "온수 사용 중",
            "Hot water in use",
        ),
        "binary_sensor.0011223344556272_hot_water_sustained": (
            "boiler_hot_water_sustained",
            "온수 연속 사용",
            "Sustained hot water use",
        ),
        "binary_sensor.001122334455_error": ("error", "오류", "Error"),
        "binary_sensor.001122334455_heater_running": (
            "mat_heater_running",
            "히터 가동(추정)",
            "Heater running (estimated)",
        ),
        "binary_sensor.001122334455_ion_care_running": (
            "mat_ion_care_running",
            "이온케어 실행 중",
            "Ion care running",
        ),
        "button.001122334455_ion_care_run": ("mat_ion_care_run", "이온케어 실행", "Run ion care"),
        "button.001122334455_left_match_temperature": (
            "mat_match_left_temperature",
            "왼쪽 온도로 맞추기",
            "Match left temperature",
        ),
        "button.001122334455_right_match_temperature": (
            "mat_match_right_temperature",
            "오른쪽 온도로 맞추기",
            "Match right temperature",
        ),
        "climate.0011223344556272_boiler_heating": ("boiler_heating", "난방", "Heating"),
        "climate.001122334455_left_thermostat": ("ble_mat_left", "왼쪽", "Left"),
        "climate.001122334455_right_thermostat": ("ble_mat_right", "오른쪽", "Right"),
        "climate.AABBCCDDEEFF_left_thermostat": ("mat_left", "좌측", "Left"),
        "climate.AABBCCDDEEFF_right_thermostat": ("mat_right", "우측", "Right"),
        "number.001122334455_on_reservation_temperature": (
            "mat_on_reservation_temperature",
            "켜짐 예약 온도",
            "On reservation temperature",
        ),
        "number.AIRONE001_humidity": ("airone_target_humidity", "희망습도", "Target humidity"),
        "select.001122334455_custom_program": (
            "mat_custom_program",
            "맞춤 수면 프로그램",
            "Custom sleep program",
        ),
        "select.001122334455_ion_care_period": ("mat_ion_care_period", "이온케어 주기", "Ion care interval"),
        "select.001122334455_left_sleep_hours": (
            "mat_left_sleep_hours",
            "왼쪽 수면 시간",
            "Left sleep duration",
        ),
        "select.001122334455_off_reservation": ("mat_off_reservation", "꺼짐 예약", "Off reservation"),
        "select.001122334455_on_reservation": ("mat_on_reservation", "켜짐 예약", "On reservation"),
        "select.001122334455_right_sleep_hours": (
            "mat_right_sleep_hours",
            "오른쪽 수면 시간",
            "Right sleep duration",
        ),
        "select.001122334455_volume": ("ble_mat_volume", "조작음", "Button sound"),
        "select.AABBCCDDEEFF_season": ("mat_season", "계절", "Season"),
        "select.AABBCCDDEEFF_volume": ("mat_volume", "조작음 음량", "Button sound volume"),
        "sensor.0011223344556272_error_code": ("error_code", "오류 코드", "Error code"),
        "sensor.0011223344556272_fault_status_1": ("boiler_fault_bits", "상태 비트 1", "Status bits 1"),
        "sensor.0011223344556272_fault_status_2": ("boiler_fault_bits", "상태 비트 2", "Status bits 2"),
        "sensor.0011223344556272_heating_circulation_flow": (
            "boiler_heating_circulation_flow",
            "난방 순환 유량",
            "Heating circulation flow",
        ),
        "sensor.0011223344556272_heating_flow_rate": (
            "boiler_heating_flow_rate",
            "난방 유량",
            "Heating flow",
        ),
        "sensor.0011223344556272_heating_intensity": (
            "boiler_heating_intensity",
            "난방 강도",
            "Heating intensity",
        ),
        "sensor.0011223344556272_hot_water_flow_rate": (
            "boiler_hot_water_flow_rate",
            "온수 최저작동유량",
            "Hot water minimum operating flow",
        ),
        "sensor.0011223344556272_hot_water_target_temperature": (
            "boiler_hot_water_target_temperature",
            "온수 설정 온도",
            "Hot water target temperature",
        ),
        "sensor.0011223344556272_hot_water_temperature": (
            "boiler_hot_water_temperature",
            "온수 온도",
            "Hot water temperature",
        ),
        "sensor.0011223344556272_indoor_humidity": ("boiler_indoor_humidity", "실내 습도", "Indoor humidity"),
        "sensor.0011223344556272_indoor_temperature": (
            "boiler_indoor_temperature",
            "실내 온도",
            "Indoor temperature",
        ),
        "sensor.0011223344556272_monthly_gas_usage": (
            "boiler_monthly_gas_usage",
            "이번 달 가스 사용량",
            "Monthly gas usage",
        ),
        "sensor.0011223344556272_ondol_target_temperature": (
            "boiler_ondol_target_temperature",
            "온돌 설정 온도",
            "Floor heating target temperature",
        ),
        "sensor.0011223344556272_operating_mode": ("boiler_operating_mode", "운전 모드", "Operating mode"),
        "sensor.0011223344556272_operating_state": ("boiler_operating_state", "운전 상태", "Operating state"),
        "sensor.0011223344556272_operation_mode": (
            "boiler_operation_mode_code",
            "운전 모드 코드",
            "Operating mode code",
        ),
        "sensor.0011223344556272_outside_temperature": (
            "boiler_outside_temperature",
            "외기 온도",
            "Outdoor temperature",
        ),
        "sensor.0011223344556272_reservation": ("boiler_reservation", "예약", "Schedule"),
        "sensor.0011223344556272_return_temperature": (
            "boiler_return_temperature",
            "난방수 환수 온도",
            "Heating return temperature",
        ),
        "sensor.0011223344556272_supply_temperature": (
            "boiler_supply_temperature",
            "난방수 공급 온도",
            "Heating supply temperature",
        ),
        "sensor.0011223344556272_wifi_rssi": ("boiler_wifi_rssi", "Wi-Fi 신호", "Wi-Fi signal"),
        "sensor.0011223344556272_yesterday_gas_usage": (
            "boiler_yesterday_gas_usage",
            "어제 가스 사용량",
            "Yesterday gas usage",
        ),
        "sensor.001122334455_error_detail": ("mat_error_detail", "오류 내용", "Error detail"),
        "sensor.001122334455_fast_heat_minutes": (
            "mat_fast_heat_minutes",
            "빠른 난방 남은 시간",
            "Fast heat remaining time",
        ),
        "sensor.001122334455_heater_temperature": (
            "mat_heater_temperature",
            "히터 온도(미확인)",
            "Heater temperature (unconfirmed)",
        ),
        "sensor.001122334455_link": ("mat_link", "블루투스 상태", "Bluetooth status"),
        "sensor.001122334455_mode": ("mat_mode", "운전 모드", "Operating mode"),
        "sensor.001122334455_off_reservation_time": (
            "mat_off_reservation_time",
            "꺼짐 예약 실행 시각",
            "Off reservation time",
        ),
        "sensor.001122334455_on_reservation_time": (
            "mat_on_reservation_time",
            "켜짐 예약 실행 시각",
            "On reservation time",
        ),
        "sensor.001122334455_water_level": ("mat_water_level", "수위", "Water level"),
        "sensor.AIRONE001_air_humidity": (
            "airone_air_monitor_humidity",
            "공기질측정기 습도",
            "Air monitor humidity",
        ),
        "sensor.AIRONE001_air_temperature": (
            "airone_air_monitor_temperature",
            "공기질측정기 온도",
            "Air monitor temperature",
        ),
        "sensor.AIRONE001_controller_humidity": (
            "airone_controller_humidity",
            "제어기 습도",
            "Controller humidity",
        ),
        "sensor.AIRONE001_controller_temperature": (
            "airone_controller_temperature",
            "제어기 온도",
            "Controller temperature",
        ),
        "sensor.AIRONE001_filter_0": ("airone_filter_single", "필터 잔량", "Filter remaining"),
        "switch.0011223344556272_boiler_power": ("boiler_power", "전원", "Power"),
        "switch.0011223344556272_dhw_boost": ("boiler_dhw_boost", "터보온수", "Turbo hot water"),
        "switch.0011223344556272_fast_dhw": ("boiler_fast_dhw", "빠른온수", "Fast hot water"),
        "switch.0011223344556272_smart_fast_dhw": (
            "boiler_smart_fast_dhw",
            "빠른온수 스마트운전",
            "Smart fast hot water",
        ),
        "switch.001122334455_custom_sleep": ("mat_custom_sleep", "맞춤 수면", "Custom sleep"),
        "switch.001122334455_enabled": ("mat_bluetooth_enabled", "블루투스 사용", "Use Bluetooth"),
        "switch.001122334455_fast_heat": ("mat_fast_heat", "빠른 난방", "Fast heat"),
        "switch.001122334455_lock": ("child_lock", "조작 잠금", "Control lock"),
        "switch.001122334455_power": ("mat_power", "전원", "Power"),
        "switch.001122334455_sleep": ("mat_sleep", "수면 모드", "Sleep mode"),
        "water_heater.0011223344556272_boiler_water_heater": ("boiler_hot_water", "온수", "Hot water"),
    },
    "single": {
        **AIRONE,
        "climate.AABBCCDDEEFF_single_thermostat": ("mat_heating", "난방", "Heating"),
        "sensor.AIRONE001_air_humidity": ("airone_air_humidity", "습도", "Humidity"),
        "sensor.AIRONE001_air_temperature": ("airone_air_temperature", "온도", "Temperature"),
        "sensor.AIRONE001_filter_0": ("airone_filter_indexed", "필터 1 잔량", "Filter 1 remaining"),
        "sensor.AIRONE001_filter_1": ("airone_filter_indexed", "필터 2 잔량", "Filter 2 remaining"),
        "sensor.AIRONE001_legacy_actual_air_volume": (
            "airone_legacy_actual_air_volume",
            "실제 풍량",
            "Actual fan speed",
        ),
        "sensor.AIRONE001_legacy_bypass_operation": (
            "airone_legacy_bypass_operation",
            "바이패스 동작",
            "Bypass operation",
        ),
        "sensor.AIRONE001_legacy_connected_sensing_box": (
            "airone_legacy_connected_sensing_box",
            "센싱박스 연결",
            "Sensing box connected",
        ),
        "sensor.AIRONE001_legacy_deep_sleep_mode": (
            "airone_legacy_deep_sleep_mode",
            "숙면 동작",
            "Sleep operation",
        ),
        "sensor.AIRONE001_legacy_error_state": ("airone_legacy_error_state", "오류 상태", "Error state"),
        "sensor.AIRONE001_legacy_filter_clean_alarm": (
            "airone_legacy_filter_clean_alarm",
            "필터 청소 알림",
            "Filter clean alert",
        ),
        "sensor.AIRONE001_legacy_filter_used_time": (
            "airone_legacy_filter_used_time",
            "필터 사용 시간",
            "Filter usage time",
        ),
        "sensor.AIRONE001_legacy_hepa_filter_clean_alarm": (
            "airone_legacy_hepa_filter_clean_alarm",
            "헤파필터 청소 알림",
            "HEPA filter clean alert",
        ),
        "sensor.AIRONE001_legacy_odu_operation_mode": (
            "airone_legacy_odu_operation_mode",
            "실외기 동작모드",
            "Outdoor unit operating mode",
        ),
        "sensor.AIRONE001_legacy_radon_stage": ("airone_legacy_radon_stage", "라돈 단계", "Radon stage"),
        "sensor.AIRONE001_legacy_set_air_volume": (
            "airone_legacy_set_air_volume",
            "설정 풍량",
            "Selected fan speed",
        ),
        "sensor.AIRONE001_legacy_set_operation_mode": (
            "airone_legacy_set_operation_mode",
            "설정 운전모드",
            "Selected operating mode",
        ),
    },
    "level": {
        "select.AABBCCDDEEFF_left_level": ("mat_level_left", "좌측 단계", "Left level"),
        "select.AABBCCDDEEFF_right_level": ("mat_level_right", "우측 단계", "Right level"),
    },
    "level_single": {
        "select.AABBCCDDEEFF_single_level": ("mat_level_single", "난방 단계", "Heating level"),
    },
    "custom": {
        "climate.AABBCCDDEEFF_left_thermostat": (None, "Sky", "Sky"),
        "climate.AABBCCDDEEFF_right_thermostat": (None, "Sea", "Sea"),
    },
    "level_custom": {
        "select.AABBCCDDEEFF_left_level": ("mat_level_zone", "Sky 단계", "Sky level"),
        "select.AABBCCDDEEFF_right_level": ("mat_level_zone", "Sea 단계", "Sea level"),
    },
}


def test_catalogs() -> None:
    english = (ROOT / "strings.json").read_bytes()
    assert english == (ROOT / "translations/en.json").read_bytes()
    assert not re.search("[가-힣]", english.decode())

    def compare(left, right):
        if isinstance(left, dict):
            assert left.keys() == right.keys()
            for key in left:
                compare(left[key], right[key])
        else:
            assert "~" not in left and "~" not in right
            assert not re.search(r"'[^']*\{\w+\}[^']*'", left)
            assert not re.search(r"'[^']*\{\w+\}[^']*'", right)
            assert sorted(re.findall(r"{\w+}", left)) == sorted(re.findall(r"{\w+}", right))

    compare(STRINGS, KOREAN)
    catalog = {(platform, key) for platform, keys in STRINGS["entity"].items() for key in keys}
    assert all(re.fullmatch("[a-z0-9_]+", key) for platform, key in catalog)
    assert all(re.fullmatch("[a-z0-9_]+", key) for key in STRINGS["exceptions"])
    ble_messages = {
        "ble_mat_" + name.removeprefix("ERROR_").lower(): {"message": value}
        for name, value in vars(connection).items() if name.startswith("ERROR_")
    }
    assert len(ble_messages) == 16
    assert {k: v for k, v in KOREAN["exceptions"].items() if k.startswith("ble_mat_")} == ble_messages
    # Each table entry is checked against the actual registry translation key below.
    assert catalog == {
        (identity.split(".")[0], key)
        for case in VARIANTS.values()
        for identity, (key, _, _) in (COMMON | case).items()
        if key
    }


@pytest.mark.parametrize("language", ["ko", "en"])
@pytest.mark.parametrize("variant", VARIANTS)
async def test_names(
    hass: HomeAssistant, variant: str, language: str, loaded_entry: MockConfigEntry, mat: FakeMat
) -> None:
    entries = [loaded_entry]
    if variant == "double":
        entries.append(await setup_mat(hass, mat))
    try:
        actual = {
            f"{e.domain}.{e.unique_id}": (e.translation_key, e.original_name)
            for entry in entries
            for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        }
        assert actual == {
            identity: (key, ko if language == "ko" else en)
            for identity, (key, ko, en) in (COMMON | VARIANTS[variant]).items()
        }
    finally:
        if len(entries) > 1:
            await hass.config_entries.async_unload(entries[1].entry_id)


EXISTING = [
    ("climate", "AABBCCDDEEFF_left_thermostat", "maeteu_jwacheuk", "침대"),
    ("sensor", "AIRONE001_air_pm2Dot5", "eeoweon_chomisemeonji", None),
    ("water_heater", "0011223344556272_boiler_water_heater", "boilreo_onsu", None),
]


@pytest.fixture
def existing(hass: HomeAssistant, config_entry: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    for platform, uid, slug, name in EXISTING:
        item = registry.async_get_or_create(
            platform, DOMAIN, uid, config_entry=config_entry, suggested_object_id=slug
        )
        if name:
            registry.async_update_entity(item.entity_id, name=name)


@pytest.mark.parametrize("language", ["ko", "en"])
@pytest.mark.parametrize("variant", ["double"])
async def test_existing_install(hass: HomeAssistant, existing: None, loaded_entry: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    for platform, uid, slug, name in EXISTING:
        item = registry.async_get(f"{platform}.{slug}")
        assert item and item.unique_id == uid and item.name == name
        assert item.translation_key and item.config_entry_id == loaded_entry.entry_id


def check_error(err: HomeAssistantError, key: str, placeholders: dict[str, str] | None = None) -> None:
    assert err.translation_domain == DOMAIN
    assert err.translation_key == key and key in STRINGS["exceptions"]
    assert err.translation_placeholders == placeholders
    assert str(err) == KOREAN["exceptions"][key]["message"].format(**(placeholders or {}))


@pytest.mark.parametrize("language", ["en"])
@pytest.mark.parametrize("variant", ["double"])
async def test_exceptions(hass: HomeAssistant, loaded_entry: MockConfigEntry, mat: FakeMat) -> None:
    coordinator = loaded_entry.runtime_data
    for entity, key in (
        (NavienSmartThermostat(coordinator, make_mat(), "left"), "mat_unsupported_hvac_mode"),
        (NavienBoilerThermostat(coordinator, make_boiler()), "boiler_unsupported_hvac_mode"),
    ):
        with pytest.raises(ServiceValidationError) as caught:
            await entity.async_set_temperature(temperature=35, hvac_mode="dry")
        check_error(caught.value, key, {"mode": "dry"})
    with pytest.raises(HomeAssistantError) as mqtt:
        coordinator._boiler_client_id()
    check_error(mqtt.value, "boiler_mqtt_not_ready")
    ble = await setup_mat(hass, mat)
    try:
        with pytest.raises(ServiceValidationError) as unsupported:
            await ble.runtime_data.async_set_hvac_mode("left", "dry")
        check_error(unsupported.value, "ble_mat_unsupported_mode", {"mode": "dry"})
    finally:
        await hass.config_entries.async_unload(ble.entry_id)
