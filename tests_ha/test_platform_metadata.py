"""Platform concurrency and stable entity metadata."""

import json
from pathlib import Path
from typing import TypeVar

from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import EntityCategory

from custom_components.navien_smarthome import (
    binary_sensor,
    button,
    climate,
    fan,
    number,
    select,
    sensor,
    switch,
    water_heater,
)
from custom_components.navien_smarthome.ble_mat.entities import (
    MatErrorDetailSensor,
    MatLinkSensor,
)
from custom_components.navien_smarthome.const import AIRONE_SENSOR_KINDS


def test_platform_updates_and_loggers() -> None:
    for platform in (binary_sensor, button, climate, fan, number, select, sensor, switch, water_heater):
        assert platform.PARALLEL_UPDATES == 0
    manifest = Path(sensor.__file__).with_name("manifest.json")
    assert json.loads(manifest.read_text())["loggers"] == ["paho.mqtt"]


T = TypeVar("T")


def metadata(entity_type: type[T]) -> T:
    """Read HA's class-defined metadata through its instance descriptors."""
    return entity_type.__new__(entity_type)


def test_sensor_units_and_categories() -> None:
    for flow in (sensor.BoilerFlowRateSensor, sensor.BoilerHeatingCirculationFlowSensor):
        assert metadata(flow).device_class == SensorDeviceClass.VOLUME_FLOW_RATE
        assert metadata(flow).native_unit_of_measurement == "L/min"
    assert metadata(number.AironeHumidityNumber).device_class == NumberDeviceClass.HUMIDITY
    assert metadata(number.AironeHumidityNumber).native_unit_of_measurement == "%"
    assert metadata(sensor.AironeFilterSensor).native_unit_of_measurement == "%"
    for kind in ("pm1Dot0", "pm2Dot5", "pm10"):
        assert AIRONE_SENSOR_KINDS[kind][1] == "μg/m³"
    assert AIRONE_SENSOR_KINDS["radon"][1] == "Bq/㎥"
    for kind in ("tvoc", "radon", "total"):
        assert AIRONE_SENSOR_KINDS[kind][2] is None
    for entity in (
        sensor.BoilerModeSensor,
        sensor.NavienSmartErrorSensor,
        sensor.AironeErrorSensor,
        MatLinkSensor,
        MatErrorDetailSensor,
    ):
        assert metadata(entity).entity_category == EntityCategory.DIAGNOSTIC
    assert metadata(sensor.BoilerErrorSensor).entity_category is None
