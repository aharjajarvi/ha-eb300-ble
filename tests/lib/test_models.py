"""Unit conversions and enum properties on the user-facing dataclasses."""

from __future__ import annotations

from eb300_ble.const import Program, SensorErrorCode, SensorType
from eb300_ble.models import HomeProgram, ThermostatStatus
from eb300_ble.protocol import HomeProgramEvent

_STATUS_KWARGS = {
    "error_flags": 0,
    "current_set_temperature": 225,
    "limiting_temperature": 180,
    "time_to_target": 0,
    "relay_on": True,
    "in_error_state": False,
    "limited_by_limiting_sensor": False,
    "power_off": False,
    "room_temperature": 210,
    "floor_temperature": 230,
    "relay_temperature": 240,
    "room_sensor_error": 0,
    "floor_sensor_error": 0,
    "current_program": 1,
    "energy_meter": 0,
}


def test_temperature_celsius_conversions():
    status = ThermostatStatus(**_STATUS_KWARGS)
    assert status.current_set_temperature_c == 22.5
    assert status.limiting_temperature_c == 18.0
    assert status.room_temperature_c == 21.0
    assert status.floor_temperature_c == 23.0
    assert status.relay_temperature_c == 24.0


def test_program_and_sensor_fault_enums():
    status = ThermostatStatus(**_STATUS_KWARGS)
    assert status.program is Program.HOME
    assert status.room_sensor_fault is SensorErrorCode.OK
    assert status.floor_sensor_fault is SensorErrorCode.OK


def test_sensor_selection_floor_with_room_limiter():
    status = ThermostatStatus(**{**_STATUS_KWARGS, "regulating_sensor": 1, "limiting_sensor": 0})
    assert status.regulating_sensor_type is SensorType.FLOOR
    assert status.limiting_sensor_type is SensorType.ROOM
    assert ThermostatStatus.from_bytes(status.to_bytes()) == status


def test_unknown_sensor_selection_reads_as_none():
    status = ThermostatStatus(**{**_STATUS_KWARGS, "regulating_sensor": 7})
    assert status.regulating_sensor_type is None


def test_sensor_error_code_4_is_no_reading_yet():
    status = ThermostatStatus(**{**_STATUS_KWARGS, "floor_sensor_error": 4})
    assert status.floor_sensor_fault is SensorErrorCode.NO_READING_YET


def test_reserved_error_flag_bit_13_is_not_named():
    """0x2000 was "power control active" in Rev 1.0; Rev 1.2 marks it reserved."""
    status = ThermostatStatus(**{**_STATUS_KWARGS, "error_flags": 0x2000 | 0x4000})
    assert status.active_error_flags == ["power_off"]


def test_home_program_bytes_round_trip():
    def empty() -> HomeProgramEvent:
        return HomeProgramEvent(active=False, hour=0, minute=0, temperature_decideg=180)

    day = [
        HomeProgramEvent(active=True, hour=6, minute=0, temperature_decideg=230),
        HomeProgramEvent(active=True, hour=22, minute=0, temperature_decideg=180),
        empty(),
        empty(),
    ]
    program = HomeProgram(days=[day.copy() for _ in range(7)])
    raw = program.to_bytes()
    assert len(raw) == 112
    assert HomeProgram.from_bytes(raw) == program
