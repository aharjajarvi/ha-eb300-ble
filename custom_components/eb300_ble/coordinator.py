"""DataUpdateCoordinator for eb300_ble: connect, handshake, read, disconnect — every cycle."""

from __future__ import annotations

import asyncio
import logging
import struct
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import IntEnum
from typing import Any, TypeVar

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    BLE_CONNECT_MAX_ATTEMPTS,
    BLE_OPERATION_TIMEOUT,
    CONNECT_RETRY_ATTEMPTS,
    DEFAULT_SCAN_TIMEOUT,
    HANDSHAKE_BUSY_RETRY_DELAY,
    POST_WRITE_SETTLE_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    WEEKDAYS,
)
from .eb300_ble.client import BleakTransport, EB300Client, clock_payload
from .eb300_ble.const import PID, KeyLock, Language, Operation, Program, ScreensaverType
from .eb300_ble.exceptions import (
    DeviceError,
    EB300ConnectionError,
    EB300Error,
    HandshakeError,
    ProtocolError,
    ValidationError,
)
from .eb300_ble.models import DeviceInfo as EB300DeviceInfo
from .eb300_ble.models import HomeProgram, ThermostatStatus
from .eb300_ble.protocol import (
    HOME_PROGRAM_EVENTS_PER_DAY,
    HomeProgramEvent,
    InnerMessage,
    home_program_event_minutes,
)

_T = TypeVar("_T")
_E = TypeVar("_E", bound=IntEnum)

_LOGGER = logging.getLogger(__name__)

# Global across every eb300_ble config entry in this HA process, not per-device.
# BLE proxy connection slots (~3 per proxy) are shared with every other
# Bluetooth integration in the house — this only guarantees eb300_ble never
# uses more than one at a time itself. With the limit at 1, a second device's
# poll simply queues behind the first rather than racing it, which is a
# stronger guarantee than a separate stagger-offset scheme would give and
# makes one unnecessary.
_CONNECTION_SEMAPHORE = asyncio.Semaphore(1)


@dataclass(slots=True)
class EB300Data:
    """One poll's worth of device state.

    The three config enums are `None` when the device reports a value this
    integration has no name for -- a newer firmware adding a display language,
    say. The entity that shows it reads `unknown`; every other entity carries on.
    """

    status: ThermostatStatus
    device_info: EB300DeviceInfo
    rssi: int | None
    key_lock: KeyLock | None
    language: Language | None
    screensaver: ScreensaverType | None
    calibration_room_decideg: int
    calibration_floor_decideg: int

    @property
    def program(self) -> Program | None:
        """The active program, or `None` for a program number with no name here.

        `ThermostatStatus.program` raises on an unknown number instead, which is
        right for the bring-up tools but would fail every entity's state write.
        """
        try:
            return Program(self.status.current_program)
        except ValueError:
            return None


class EB300Coordinator(DataUpdateCoordinator[EB300Data]):
    """Polls one EB-Therm 300 thermostat."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        address: str,
        psk: bytes,
        update_interval_seconds: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"eb300_ble ({address})",
            update_interval=timedelta(seconds=update_interval_seconds),
        )
        self.address = address
        self._psk = psk
        # Device info (model/serial/firmware) never changes post-pairing —
        # read once on the first successful poll and cached, not re-fetched
        # every cycle.
        self._device_info: EB300DeviceInfo | None = None
        self._unsub_settle_refresh: CALLBACK_TYPE | None = None
        # (setting, raw value) pairs already logged, so an unknown value is
        # reported once per HA run rather than on every poll.
        self._reported_unknown: set[tuple[str, int]] = set()

    async def async_shutdown(self) -> None:
        self._cancel_settle_refresh()
        await super().async_shutdown()

    async def _async_update_data(self) -> EB300Data:
        try:
            return await self._with_client(self._poll)
        except (EB300Error, TimeoutError) as exc:
            if isinstance(exc, HandshakeError) and exc.is_psk_rejection:
                # The key is dead, not the link — Ebeco re-issues a PSK every
                # time local API is toggled in their app. Hand it to HA's reauth
                # machinery (config_flow.async_step_reauth) so the user gets a
                # "reconfigure" prompt instead of a repair-less entry retrying a
                # key the device will never accept.
                raise ConfigEntryAuthFailed(f"{self.address} rejected the stored PSK: {exc}") from exc
            # `str(TimeoutError())` is empty; fall back to the type name so the
            # log line never trails off after the colon.
            raise UpdateFailed(
                f"Could not read {self.address} after {CONNECT_RETRY_ATTEMPTS} attempt(s): "
                f"{str(exc) or type(exc).__name__}"
            ) from exc

    async def _poll(self, client: EB300Client) -> EB300Data:
        if self._device_info is None:
            self._device_info = await client.read_device_info()
        status = await client.read_status()

        # Config-category values (key lock, language, screensaver, calibration)
        # aren't part of the 0x1004 status struct, so they need their own GETs
        # — batched into one encrypted frame to keep this to a single extra
        # round trip per poll cycle rather than four.
        #
        # The clock write rides in the same frame. The thermostat has no time
        # source of its own, and Open API Rev 1.2 §5.2 asks for the time on
        # every connection, as the Ebeco app does. It is the one request here
        # allowed to fail without failing the poll.
        responses = await client.request_batch(
            [
                (Operation.GET, PID.KEY_LOCK, b""),
                (Operation.GET, PID.LANGUAGE, b""),
                (Operation.GET, PID.SCREENSAVER_TYPE, b""),
                (Operation.GET, PID.CALIBRATION_USER, b""),
                (Operation.SET, PID.NTP_TIME, clock_payload()),
            ],
            raise_on_error=False,
        )
        for response in responses[:4]:
            if response.error:
                raise DeviceError(response.error, pid=response.pid)
        key_lock_resp, language_resp, screensaver_resp, calibration_resp, clock_resp = responses
        if clock_resp.error:
            _LOGGER.debug("%s did not take the clock: %s", self.address, DeviceError(clock_resp.error, pid=PID.NTP_TIME))
        # Room and floor only: the triplet's third value is the relay offset,
        # which the device forces to 0 and nothing here uses.
        if len(calibration_resp.data) < 4:
            raise ProtocolError(f"Calibration payload too short: {len(calibration_resp.data)} < 4 bytes")
        room_decideg, floor_decideg = struct.unpack_from("<hh", calibration_resp.data)

        service_info = bluetooth.async_last_service_info(self.hass, self.address, connectable=True)
        rssi = service_info.rssi if service_info else None

        assert self._device_info is not None
        data = EB300Data(
            status=status,
            device_info=self._device_info,
            rssi=rssi,
            key_lock=self._known(KeyLock, "key lock", key_lock_resp),
            language=self._known(Language, "language", language_resp),
            screensaver=self._known(ScreensaverType, "screensaver", screensaver_resp),
            calibration_room_decideg=room_decideg,
            calibration_floor_decideg=floor_decideg,
        )
        if data.program is None:
            self._report_unknown("program", status.current_program)
        return data

    def _known(self, enum: type[_E], setting: str, response: InnerMessage) -> _E | None:
        """Decode a one-byte setting, or `None` if the device sent a value with no name here.

        An empty payload is a malformed response and fails the poll like any
        other protocol error. An unknown value is not: before this, one
        unrecognised byte raised a bare `ValueError` out of `_poll`, and HA
        marked every entity of the device unavailable over one setting.
        """
        if not response.data:
            raise ProtocolError(f"Empty {setting} payload")
        raw = response.data[0]
        try:
            return enum(raw)
        except ValueError:
            self._report_unknown(setting, raw)
            return None

    def _report_unknown(self, setting: str, raw: int) -> None:
        if (setting, raw) in self._reported_unknown:
            return
        self._reported_unknown.add((setting, raw))
        _LOGGER.warning(
            "%s reported %s %d, which this integration does not recognise; that entity "
            "shows unknown until it does. Please report it at "
            "https://github.com/aharjajarvi/ha-eb300-ble/issues with the firmware version",
            self.address,
            setting,
            raw,
        )

    # ── Writes ────────────────────────────────────────────────────────────
    #
    # Every setter connects, performs the SET, disconnects, then polls once
    # more POST_WRITE_SETTLE_SECONDS later — so entities reflect the change
    # within seconds instead of waiting up to `poll_interval` for the next
    # scheduled poll. See `_write` for why the poll is delayed.

    async def async_set_power(self, on: bool) -> None:
        await self._write(lambda client: client.set_power(on))

    async def async_set_manual_temp(self, decideg: int) -> None:
        await self._write(lambda client: client.set_manual_temp(decideg))

    async def async_set_override_temp(self, decideg: int) -> None:
        await self._write(lambda client: client.set_override_temp(decideg))

    async def async_set_program(self, program: Program) -> None:
        await self._write(lambda client: client.set_program(program))

    async def async_set_key_lock(self, locked: bool) -> None:
        await self._write(lambda client: client.set_key_lock(locked))

    async def async_set_language(self, language: Language) -> None:
        await self._write(lambda client: client.set_language(language))

    async def async_set_screensaver(self, screensaver: ScreensaverType) -> None:
        await self._write(lambda client: client.set_screensaver(screensaver))

    async def async_set_calibration(self, *, room_decideg: int, floor_decideg: int) -> None:
        await self._write(lambda client: client.set_calibration(room_decideg=room_decideg, floor_decideg=floor_decideg))

    async def async_sync_clock(self) -> None:
        await self._write(lambda client: client.sync_clock())

    # ── Home program (exposed as services, not entities) ────────────────────

    async def async_get_home_program(self) -> HomeProgram:
        try:
            return await self._with_client(lambda client: client.read_home_program())
        except TimeoutError as exc:
            raise HomeAssistantError(
                f"Could not read {self.address}: timed out after "
                f"{CONNECT_RETRY_ATTEMPTS} attempt(s) of {BLE_OPERATION_TIMEOUT:.0f}s"
            ) from exc
        except EB300Error as exc:
            raise HomeAssistantError(f"Could not read {self.address}: {exc}") from exc

    async def async_set_home_program(self, updates: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
        """GET -> merge -> SET -> verify-readback, all inside one connection.

        Kept separate from `_write` (rather than reusing it) because a bad
        schedule must surface as `ServiceValidationError` — a user-input
        error HA renders without a traceback — not the generic
        `HomeAssistantError` every other write path uses for connectivity
        failures. Merging `ValidationError` into `_write`'s
        existing catch-all would change that behaviour for every other write
        method too.
        """

        async def _op(client: EB300Client) -> None:
            current = await client.read_home_program()
            merged = merge_home_program(current, updates)
            await client.set_home_program(merged)
            readback = await client.read_home_program()
            if readback != merged:
                raise EB300ConnectionError(
                    f"Home program write to {self.address} did not verify: device readback "
                    "does not match what was written"
                )

        try:
            await self._with_client(_op)
        except ValidationError as exc:
            raise ServiceValidationError(str(exc)) from exc
        except TimeoutError as exc:
            raise HomeAssistantError(
                f"Could not write to {self.address}: timed out after "
                f"{CONNECT_RETRY_ATTEMPTS} attempt(s) of {BLE_OPERATION_TIMEOUT:.0f}s"
            ) from exc
        except EB300Error as exc:
            raise HomeAssistantError(f"Could not write to {self.address}: {exc}") from exc
        # Same delayed poll as every other write: in the Home program a new
        # schedule can change the setpoint in force, and a read made straight
        # after a SET still returns the old one.
        self._schedule_settle_refresh()

    async def _write(self, op: Callable[[EB300Client], Awaitable[None]]) -> None:
        """SET, then poll once POST_WRITE_SETTLE_SECONDS later.

        Not an immediate refresh: a status read right after a SET returns the
        pre-write state (see the constant for the evidence), so the entity
        showed the old value until the next scheduled poll.
        """
        # Translate library errors to HomeAssistantError here, once, rather
        # than in each of the seven entity write methods. HA treats any other
        # exception escaping a service call as an integration bug and logs a
        # full traceback at ERROR instead of showing the user a readable
        # message. See docs/HARDWARE_NOTES.md.
        try:
            await self._with_client(op)
        except TimeoutError as exc:
            # Carries no message of its own, and BLE_OPERATION_TIMEOUT makes it
            # the usual outcome for an unreachable device — spell it out rather
            # than showing the user a message ending in a bare colon.
            raise HomeAssistantError(
                f"Could not write to {self.address}: timed out after "
                f"{CONNECT_RETRY_ATTEMPTS} attempt(s) of {BLE_OPERATION_TIMEOUT:.0f}s"
            ) from exc
        except EB300Error as exc:
            raise HomeAssistantError(f"Could not write to {self.address}: {exc}") from exc
        self._schedule_settle_refresh()

    def _schedule_settle_refresh(self) -> None:
        # One pending settle poll at most: a later write restarts the wait
        # rather than stacking a second connection behind the first.
        self._cancel_settle_refresh()

        async def _settle_refresh(_now: Any) -> None:
            self._unsub_settle_refresh = None
            # async_refresh, not async_request_refresh: the latter goes through
            # HA's refresh debouncer, whose 10 s cooldown deferred the refresh
            # of a second edit made shortly after a first one.
            await self.async_refresh()

        self._unsub_settle_refresh = async_call_later(self.hass, POST_WRITE_SETTLE_SECONDS, _settle_refresh)

    def _cancel_settle_refresh(self) -> None:
        if self._unsub_settle_refresh is not None:
            self._unsub_settle_refresh()
            self._unsub_settle_refresh = None

    # ── Shared connect/retry plumbing ────────────────────────────────────

    async def _with_client(self, op: Callable[[EB300Client], Awaitable[_T]]) -> _T:
        return await async_with_retries(self._run_once, op, self.address)

    async def _run_once(self, op: Callable[[EB300Client], Awaitable[_T]]) -> _T:
        return await async_run_once(self.hass, self.address, self._psk, op)


# Module level rather than coordinator methods so the config flow validates a
# key over exactly the same path the coordinator polls over: the same HA-routed
# connection, the same one-at-a-time lock and the same time limit. A setup
# attempt against an unreachable thermostat is otherwise the one operation
# free to hold a proxy slot for minutes.


async def async_with_retries(
    run_once: Callable[[Callable[[EB300Client], Awaitable[_T]]], Awaitable[_T]],
    op: Callable[[EB300Client], Awaitable[_T]],
    address: str,
) -> _T:
    """Run `op` over a fresh connection, retrying up to CONNECT_RETRY_ATTEMPTS times."""
    last_error: Exception | None = None
    for attempt in range(1, CONNECT_RETRY_ATTEMPTS + 1):
        try:
            return await run_once(op)
        except (EB300Error, TimeoutError) as exc:
            last_error = exc
            _LOGGER.debug("Attempt %d/%d for %s failed: %s", attempt, CONNECT_RETRY_ATTEMPTS, address, exc)
            if isinstance(exc, HandshakeError) and exc.is_psk_rejection:
                # Nothing to retry: the device has refused this key, and two
                # more attempts only burn shared BLE connection slots before
                # failing the same way.
                break
            if isinstance(exc, HandshakeError) and exc.is_busy and attempt < CONNECT_RETRY_ATTEMPTS:
                await asyncio.sleep(HANDSHAKE_BUSY_RETRY_DELAY)
    assert last_error is not None
    raise last_error


async def async_run_once(
    hass: HomeAssistant, address: str, psk: bytes, op: Callable[[EB300Client], Awaitable[_T]]
) -> _T:
    """Connect, hand the client to `op`, disconnect. One attempt."""
    # Resolve through HA's own Bluetooth manager, not our own scan: it
    # already tracks every proxy (both of them, in this house) and their
    # signal quality, and routes to the best one. Passing a bare address
    # to BleakTransport would make it do its own uncoordinated
    # BleakScanner.find_device_by_address() instead — the exact pattern
    # habluetooth's "connect() called without bleak-retry-connector"-style
    # warnings exist to catch (docs/HARDWARE_NOTES.md).
    ble_device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        raise EB300ConnectionError(f"{address} not currently visible to any Bluetooth scanner")

    async with _CONNECTION_SEMAPHORE:
        transport = BleakTransport(ble_device, scan_timeout=DEFAULT_SCAN_TIMEOUT, max_attempts=BLE_CONNECT_MAX_ATTEMPTS)
        client = EB300Client(transport, psk, request_timeout=REQUEST_TIMEOUT_SECONDS)
        try:
            # Timeout inside the semaphore, not around it: an operation
            # queued behind another one must not be charged for the time it
            # spent waiting its turn. Disconnect stays outside the scope so
            # teardown always runs. TimeoutError is retryable in
            # async_with_retries, so a timed-out attempt still gets its second
            # chance. See BLE_OPERATION_TIMEOUT in const.py for why this is
            # the only lever available here.
            async with asyncio.timeout(BLE_OPERATION_TIMEOUT):
                await client.connect()
                return await op(client)
        finally:
            await client.disconnect()


def merge_home_program(current: HomeProgram, updates: Mapping[str, Sequence[Mapping[str, Any]]]) -> HomeProgram:
    """Merge partial per-weekday event lists onto a full 7-day program.

    - Days absent from `updates` are left byte-for-byte unchanged.
    - Given events default to `active=True`; pass `active: false` to keep a slot's
      time and temperature but stop it firing. An inactive event still needs a
      valid, in-order time, since the ordering check spans inactive events too.
    - A day given fewer than 4 events fills the remaining slots as inactive,
      keeping the device's own existing temperature and, where it still falls
      in order, its existing time. An existing time that would now come
      *before* the slot ahead of it takes that slot's time instead: the
      device checks order across inactive slots too, and the user never wrote
      those slots, so they must not be what makes a valid edit fail. A device
      day that is (unexpectedly) shorter than 4 events repeats the previous
      slot's values.

    The padding never introduces a disorder, so an order violation in the
    result always comes from the events the caller gave -- which
    `validate_home_program_day` can catch before any connection is made.

    Raises `eb300_ble.exceptions.ValidationError` — via `HomeProgram.to_bytes()`
    inside `EB300Client.set_home_program`, not here — if the merged result
    violates a device constraint; this function itself only validates that a
    day was not given more than 4 events.
    """
    new_days = list(current.days)
    for day_idx, day_name in enumerate(WEEKDAYS):
        if day_name not in updates:
            continue
        given = updates[day_name]
        if len(given) > HOME_PROGRAM_EVENTS_PER_DAY:
            raise ValidationError(
                f"{day_name}: at most {HOME_PROGRAM_EVENTS_PER_DAY} events allowed, got {len(given)}"
            )
        existing_day = current.days[day_idx]
        new_events = parse_home_program_events(given)
        for i in range(len(given), HOME_PROGRAM_EVENTS_PER_DAY):
            if i < len(existing_day):
                source = existing_day[i]
            elif new_events:
                source = new_events[-1]
            else:
                source = HomeProgramEvent(active=False, hour=0, minute=0, temperature_decideg=0)
            hour, minute = source.hour, source.minute
            if new_events and home_program_event_minutes(source) < home_program_event_minutes(new_events[-1]):
                hour, minute = new_events[-1].hour, new_events[-1].minute
            new_events.append(
                HomeProgramEvent(
                    active=False,
                    hour=hour,
                    minute=minute,
                    temperature_decideg=source.temperature_decideg,
                )
            )
        new_days[day_idx] = new_events
    return HomeProgram(days=new_days)


def parse_home_program_events(given: Sequence[Mapping[str, Any]]) -> list[HomeProgramEvent]:
    """Service-call events (already schema-validated) -> `HomeProgramEvent`s, in order."""
    events: list[HomeProgramEvent] = []
    for item in given:
        hour, minute = _parse_hh_mm(str(item["time"]))
        events.append(
            HomeProgramEvent(
                active=bool(item.get("active", True)),
                hour=hour,
                minute=minute,
                temperature_decideg=round(float(item["temperature"]) * 10),
            )
        )
    return events


def _parse_hh_mm(value: str) -> tuple[int, int]:
    """Parse "HH:MM" — format already enforced by the service schema (services.py)."""
    hour_str, _, minute_str = value.partition(":")
    return int(hour_str), int(minute_str)
