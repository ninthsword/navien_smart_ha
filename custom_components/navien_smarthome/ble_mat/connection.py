"""The link to one mat: the reconnect loop, the status it publishes and the command path.

The only module that writes to the mat. Errors are logged by type only, because a Bluetooth
library's message can hold the device address.
"""

from __future__ import annotations

import asyncio
import logging
import math
from asyncio import sleep
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, Literal

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.storage import Store

from ..const import DOMAIN
from . import transport
from .programs import CustomProgram, Section, read_program
from .protocol import (
    HEAT_BOTH,
    HEAT_LEFT_ONLY,
    HEAT_RIGHT_ONLY,
    INITIAL_TARGET,
    MODE_CUSTOM_SLEEP,
    MODE_HEAT,
    MODE_OFF,
    MODE_RESERVATION,
    MODE_SLEEP,
    REPLY_AUTHENTICATED,
    REPLY_ISSUED,
    REPLY_REFUSED,
    HandshakeReply,
    MatState,
    MatStatus,
    build_authentication_frame,
    build_custom_sleep_frame,
    build_custom_sleep_stop_frame,
    build_fast_heat_frame,
    build_heating_frame,
    build_ion_care_frame,
    build_off_frame,
    build_off_lock_frame,
    build_off_reservation_frame,
    build_on_reservation_frame,
    build_registration_frame,
    build_sleep_frame,
    build_volume_frame,
    merge_one_side,
    parse_frame,
    parse_status,
)

_LOGGER = logging.getLogger(__name__)

CONF_MAT_ID = "mat_id"

RETRY_DELAY = 30.0
RETRY_FLOOR = 1.0
ADVERTISEMENT_POLL_INTERVAL = 0.5
SILENCE_TIMEOUT = 60.0
DISPLAY_GRACE = 3.0
STABLE_STATUS_TIME = 60.0
REPLY_TIMEOUT = 15.0
FIRST_STATUS_TIMEOUT = 15.0
CONFIRM_TIMEOUT = 3.0
SEND_TIMEOUT = 10.0
SEND_ATTEMPTS = 2
MAX_REFUSALS = 3

STORAGE_VERSION = 1

LINK_DISABLED = "사용 안 함"
LINK_CONNECTING = "연결 중"
LINK_CONNECTED = "연결됨"
LINK_NEEDS_REGISTRATION = "재등록 필요"
LINK_STATES = [LINK_DISABLED, LINK_CONNECTING, LINK_CONNECTED, LINK_NEEDS_REGISTRATION]

SIDE_LEFT = "left"
SIDE_RIGHT = "right"

HVAC_HEAT = "heat"
HVAC_OFF = "off"

ERROR_NO_LINK = "블루투스 매트와 연결되어 있지 않습니다."
ERROR_OTHER_MODE = "매트가 다른 운전 모드(수면 등)일 때는 제어할 수 없습니다."
ERROR_UNCONFIRMED = "매트가 명령을 확인해 주지 않았습니다."
ERROR_OFF_TEMPERATURE = "매트가 꺼져 있을 때는 온도만 바꿀 수 없습니다. 먼저 매트를 켜 주세요."
ERROR_UNSUPPORTED_MODE = "이 매트는 '{mode}' 모드를 지원하지 않습니다."
ERROR_NOT_HEATING = "매트가 난방 중일 때만 사용할 수 있습니다."
ERROR_LOCK_STATE = "지금 상태에서는 조작 잠금을 바꿀 수 없습니다."
ERROR_SIDE_OFF = "이쪽이 켜져 있을 때만 사용할 수 있습니다."
ERROR_RESERVATION_STATE = "지금 상태에서는 이 예약을 설정할 수 없습니다."
ERROR_RESERVATION_TEMPERATURE = "켜짐 예약 온도가 매트의 온도 범위를 벗어났습니다."
ERROR_SLEEP_STATE = "지금 상태에서는 수면 모드를 실행할 수 없습니다."
ERROR_SLEEP_TEMPERATURE = "수면 적정 온도로 변경 후 실행해 주세요."
ERROR_CUSTOM_PROGRAM = "맞춤 수면 프로그램을 먼저 구성해 주세요."
ERROR_CUSTOM_STATE = "지금 상태에서는 맞춤 수면을 실행할 수 없습니다."
ERROR_CUSTOM_TEMPERATURE = "맞춤 수면 프로그램의 온도가 매트의 온도 범위를 벗어났습니다."
ERROR_CUSTOM_SIDE_OFF = "작동할 편측의 난방이 꺼져 있습니다. 난방을 켠 후 재시도 해주세요."

INITIAL_SLEEP_HOURS = 8


class RegistrationRefused(Exception):
    """The mat refused registration."""


class RegistrationNoStatus(Exception):
    """The mat registered but sent no status in time."""


class _LinkError(Exception):
    """One failed attempt of the reconnect loop."""


class _Refused(_LinkError):
    """The mat refused the stored id."""


class _DeviceNotFound(_LinkError):
    """Home Assistant has no connectable device for this address."""


@dataclass(frozen=True)
class Registration:
    """What a successful registration learned."""

    issued_id: bytes
    is_double: bool


@dataclass(frozen=True)
class Reservation:
    """The active reservation, retained across gaps in live status."""

    kind: Literal["off", "on"]
    set_hours: int | None
    last_reported_hours: int | None
    run_time: datetime | None


@dataclass(frozen=True)
class _Send:
    frame: bytes
    confirmed: Callable[[MatStatus], bool]
    reservation_kind: Literal["off", "on"] | None = None


@dataclass(frozen=True)
class _Intent:
    """What a command decided on its first attempt; a resend builds the same frame anew."""

    send: Callable[[MatStatus], _Send]
    # What must still be true for a resend; without it a command must not repeat itself on a mat
    # that has moved on, such as turning back on one that left the heating state meanwhile.
    holds: Callable[[MatStatus], bool] | None = None
    following: _Intent | None = None


def _store_for(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.ble_mat.{entry_id}")


async def async_remove_store(hass: HomeAssistant, entry_id: str) -> None:
    await _store_for(hass, entry_id).async_remove()


async def _async_close(client: Any) -> None:
    """Disconnect, whatever state the link is in."""
    try:
        await transport.async_disconnect(client)
    except Exception as err:
        _LOGGER.debug("블루투스 연결 해제 중 오류: %s", type(err).__name__)


async def async_register_mat(hass: HomeAssistant, address: str) -> Registration:
    """Register with a mat in pairing mode; the registration frame goes first."""
    device = transport.async_ble_device(hass, address)
    if device is None:
        raise _LinkError
    replies: asyncio.Queue[HandshakeReply] = asyncio.Queue()
    first_status: asyncio.Future[MatStatus] = hass.loop.create_future()
    authenticated = False

    def on_frame(data: bytes) -> None:
        nonlocal authenticated
        frame = parse_frame(data)
        if isinstance(frame, HandshakeReply):
            # Set here, not when the flow resumes: a status can follow in the same tick.
            authenticated = frame.code == REPLY_AUTHENTICATED
            replies.put_nowait(frame)
        elif isinstance(frame, MatStatus) and authenticated and not first_status.done():
            first_status.set_result(frame)

    client = await transport.async_connect(device, lambda: None)
    try:
        await transport.async_start_notify(client, on_frame)
        await transport.async_write(client, build_registration_frame())
        issued = await _async_reply(replies)
        if issued.code != REPLY_ISSUED or issued.issued_id is None:
            raise RegistrationRefused
        await transport.async_write(
            client, build_authentication_frame(issued.issued_id)
        )
        if (await _async_reply(replies)).code != REPLY_AUTHENTICATED:
            raise RegistrationRefused
        try:
            async with asyncio.timeout(FIRST_STATUS_TIMEOUT):
                status = await first_status
        except TimeoutError as err:
            raise RegistrationNoStatus from err
        return Registration(issued.issued_id, status.is_double)
    finally:
        await _async_close(client)


async def _async_reply(replies: asyncio.Queue[HandshakeReply]) -> HandshakeReply:
    async with asyncio.timeout(REPLY_TIMEOUT):
        return await replies.get()


def round_half_up(value: float) -> int:
    return math.floor(value + 0.5)


class MatConnection:
    """Holds one Bluetooth mat entry's link."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry[Any]) -> None:
        self.hass = hass
        self.entry = entry
        self.address: str = entry.data[CONF_ADDRESS]
        self._mat_id = bytes.fromhex(entry.data[CONF_MAT_ID])
        self._store = _store_for(hass, entry.entry_id)
        self.enabled = True
        self.status: MatStatus | None = None
        self._display_snapshot: MatStatus | None = None
        self._display_deadline: float | None = None
        self._display_expiry: asyncio.TimerHandle | None = None
        self._immediate_retry_available = True
        self._retry_immediately = False
        self._stable_since: float | None = None
        self.stored_status: MatStatus | None = None
        self.reservation: Reservation | None = None
        # Each side's estimated call for heat; see _track_heat_calls.
        self.heat_calls = {SIDE_LEFT: False, SIDE_RIGHT: False}
        self.on_reservation_temperature = INITIAL_TARGET
        self.left_sleep_hours = INITIAL_SLEEP_HOURS
        self.right_sleep_hours = INITIAL_SLEEP_HOURS
        self.custom_program = 1
        self.authenticated = False
        self.needs_registration = False
        self._listeners: list[CALLBACK_TYPE] = []
        self._task: asyncio.Task[None] | None = None
        self._client: Any = None
        self._generation = 0
        self._lost = asyncio.Event()
        self._activity = asyncio.Event()
        self._changed = asyncio.Event()
        self._since_send: list[MatStatus] | None = None
        self._reservation_set_kind: Literal["off", "on"] | None = None
        self._reply: asyncio.Future[HandshakeReply | None] | None = None
        self._command_lock = asyncio.Lock()
        self._refusals = 0
        self._cache_cleared = False
        self._attempt_authenticated = False
        self._attempt_unexpected_disconnect = False
        self._connect_attempts = 0
        self._authenticated_sessions = 0
        self._unexpected_disconnects = 0
        self._silence_timeouts = 0
        self._immediate_retries = 0
        self._connect_failures = 0
        self._last_disconnect_reason: str | None = None
        self._last_disconnect: float | None = None
        self._last_loss: float | None = None
        self._connected_since: float | None = None
        self._last_reconnect_seconds: float | None = None

    @property
    def display_status(self) -> MatStatus | None:
        """Expose confirmed values briefly without making them live command state."""
        if self.status is not None:
            return self.status
        if self._display_deadline is not None and monotonic() < self._display_deadline:
            return self._display_snapshot
        return None

    @callback
    def _clear_display(self) -> None:
        if self._display_expiry is not None:
            self._display_expiry.cancel()
            self._display_expiry = None
        self._display_snapshot = None
        self._display_deadline = None

    @callback
    def _retain_display(self, status: MatStatus) -> None:
        self._clear_display()
        self._display_snapshot = status
        deadline = self._display_deadline = monotonic() + DISPLAY_GRACE

        @callback
        def expire() -> None:
            if self._display_snapshot is not status or self._display_deadline != deadline:
                return
            remaining = deadline - monotonic()
            if remaining > 0:
                self._display_expiry = self.hass.loop.call_later(remaining, expire)
                return
            self._clear_display()
            self._publish()

        self._display_expiry = self.hass.loop.call_later(
            max(0.0, deadline - monotonic()), expire
        )

    @property
    def link_state(self) -> str:
        if not self.enabled:
            return LINK_DISABLED
        if self.needs_registration:
            return LINK_NEEDS_REGISTRATION
        return LINK_CONNECTED if self.authenticated else LINK_CONNECTING

    async def async_load(self) -> None:
        """Read the switch state and the stored heating status before the loop starts."""
        data = await self._store.async_load()
        if not isinstance(data, dict):
            data = {}
        self.enabled = data.get("enabled", True)
        self.stored_status = _parse_stored_status(data.get("heating_status"))
        self.reservation = _parse_reservation(data.get("reservation"))
        self.on_reservation_temperature = _stored_integer(
            data.get("on_reservation_temperature"), 25, 50, INITIAL_TARGET
        )
        self.left_sleep_hours = _stored_integer(
            data.get("left_sleep_hours"), 5, 10, INITIAL_SLEEP_HOURS
        )
        self.right_sleep_hours = _stored_integer(
            data.get("right_sleep_hours"), 5, 10, INITIAL_SLEEP_HOURS
        )
        self.custom_program = _stored_integer(data.get("custom_program"), 1, 3, 1)

    def _payload(self) -> dict[str, Any]:
        stored = self.stored_status
        reservation = self.reservation
        return {
            "enabled": self.enabled,
            "heating_status": None if stored is None else stored.raw.hex(),
            "on_reservation_temperature": self.on_reservation_temperature,
            "left_sleep_hours": self.left_sleep_hours,
            "right_sleep_hours": self.right_sleep_hours,
            "custom_program": self.custom_program,
            "reservation": None if reservation is None else {
                "kind": reservation.kind,
                "set_hours": reservation.set_hours,
                "last_reported_hours": reservation.last_reported_hours,
                "run_time": (
                    None if reservation.run_time is None else reservation.run_time.isoformat()
                ),
            },
        }

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> CALLBACK_TYPE:
        self._listeners.append(listener)

        def remove() -> None:
            self._listeners.remove(listener)

        return remove

    @callback
    def _publish(self) -> None:
        if self.display_status is None:
            # Nothing is shown, so a remembered call would be stale by the next status.
            self.heat_calls.update({SIDE_LEFT: False, SIDE_RIGHT: False})
        self._changed.set()
        for listener in list(self._listeners):
            listener()

    @callback
    def async_start(self) -> None:
        """Start the loop in the background, if the switch allows it."""
        if not self.enabled or self._task is not None:
            return
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_run(), "navien_ble_mat"
        )

    async def async_stop(self) -> None:
        """Cancel the loop, which always disconnects, and save the store."""
        await self._async_cancel_loop()
        await self._store.async_save(self._payload())

    async def _async_cancel_loop(self) -> None:
        self._generation += 1
        self._last_loss = None
        self._retry_immediately = False
        self._clear_display()
        self._link_lost()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def async_set_enabled(self, enabled: bool) -> None:
        """Drop the link and stay away, or start again from a clean slate."""
        if enabled == self.enabled:
            return
        self.enabled = enabled
        await self._async_cancel_loop()
        self.needs_registration = False
        await self._store.async_save(self._payload())
        self.async_start()
        self._publish()

    def _record_disconnect(self, reason: str) -> None:
        self._last_disconnect_reason = reason
        self._last_disconnect = monotonic()

    def _mark_authenticated(self) -> None:
        self.authenticated = True
        self._authenticated_sessions += 1
        self._connected_since = monotonic()
        if self._last_loss is not None:
            self._last_reconnect_seconds = round(
                max(0.0, self._connected_since - self._last_loss), 2
            )
            self._last_loss = None

    async def _async_run(self) -> None:
        self._refusals = 0
        self._cache_cleared = False
        retry_floor = RETRY_FLOOR
        while True:
            try:
                await self._async_attempt()
            except _Refused:
                self._connect_failures += 1
                self._record_disconnect("refused")
                self._refusals += 1
                if self._refusals >= MAX_REFUSALS:
                    _LOGGER.warning("블루투스 매트가 등록을 거부했습니다. 다시 등록해 주세요.")
                    self.needs_registration = True
                    self._publish()
                    return
                await sleep(RETRY_DELAY)
                continue
            except Exception as err:
                self._refusals = 0
                if not self._attempt_authenticated:
                    self._connect_failures += 1
                    if not self._attempt_unexpected_disconnect:
                        self._record_disconnect(
                            "device_not_found"
                            if isinstance(err, _DeviceNotFound)
                            else type(err).__name__
                        )
                if self._attempt_authenticated or isinstance(err, _DeviceNotFound):
                    retry_floor = RETRY_FLOOR
                else:
                    retry_floor = min(retry_floor * 2, RETRY_DELAY)
                _LOGGER.debug("블루투스 매트 연결 실패: %s", type(err).__name__)
            if self._retry_immediately:
                self._retry_immediately = False
                continue
            await self._async_wait_retry(retry_floor)

    async def _async_wait_retry(self, floor: float) -> None:
        """Wait out the floor, then watch fresh advertisements until the retry deadline."""
        deadline = monotonic() + RETRY_DELAY
        await sleep(min(floor, RETRY_DELAY))
        if floor >= RETRY_DELAY:
            return
        have_baseline = False
        baseline: float | None = None
        while monotonic() < deadline:
            try:
                latest = transport.async_last_advertisement_time(self.hass, self.address)
            except Exception:
                # A failed read is not evidence that the mat has returned.
                pass
            else:
                if have_baseline and latest != baseline:
                    return
                baseline = latest
                have_baseline = True
            await sleep(
                min(ADVERTISEMENT_POLL_INTERVAL, max(0.0, deadline - monotonic()))
            )

    async def _async_attempt(self) -> None:
        self._connect_attempts += 1
        self._attempt_authenticated = False
        self._attempt_unexpected_disconnect = False
        device = transport.async_ble_device(self.hass, self.address)
        if device is None:
            raise _DeviceNotFound("not seen")
        self._generation += 1
        generation = self._generation
        connected = False

        @callback
        def on_disconnect() -> None:
            # bleak reports each internal retry of one connect (BlueZ's
            # le-connection-abort-by-local) as a disconnect; only a link that
            # async_connect returned can be lost.
            if connected and generation == self._generation:
                self._generation += 1
                self._attempt_unexpected_disconnect = True
                self._unexpected_disconnects += 1
                self._record_disconnect("unexpected_disconnect")
                if self.authenticated and self._last_loss is None:
                    self._last_loss = self._last_disconnect
                self._link_lost(unexpected=True)

        @callback
        def on_frame(data: bytes) -> None:
            if generation == self._generation:
                self._handle_frame(data)

        self._lost.clear()
        self._activity.clear()
        self._reply = self.hass.loop.create_future()
        client = await transport.async_connect(device, on_disconnect)
        connected = True
        self._client = client
        try:
            await self._async_subscribe(client, on_frame)
            await transport.async_write(client, build_authentication_frame(self._mat_id))
            async with asyncio.timeout(REPLY_TIMEOUT):
                reply = await self._reply
            if reply is None:
                raise _LinkError("link lost")
            if reply.code == REPLY_REFUSED:
                raise _Refused
            if reply.code != REPLY_AUTHENTICATED:
                raise _LinkError("unexpected reply")
            self._attempt_authenticated = True
            self._publish()
            await self._async_watch()
        finally:
            self._generation += 1
            self._link_lost()
            self._client = None
            await _async_close(client)

    async def _async_subscribe(
        self, client: Any, on_frame: Callable[[bytes], None]
    ) -> None:
        try:
            await transport.async_start_notify(client, on_frame)
        except transport.MissingCharacteristic:
            if not self._cache_cleared:
                self._cache_cleared = True
                await transport.async_clear_cache(client)
            raise

    async def _async_watch(self) -> None:
        """Return only by raising: the link was lost or fell silent."""
        while True:
            if self._lost.is_set():
                raise _LinkError("link lost")
            self._activity.clear()
            try:
                async with asyncio.timeout(SILENCE_TIMEOUT):
                    await self._activity.wait()
            except TimeoutError:
                self._silence_timeouts += 1
                self._record_disconnect("silence_timeout")
                if self._last_loss is None:
                    self._last_loss = self._last_disconnect
                self._clear_display()
                raise

    @callback
    def _link_lost(self, *, unexpected: bool = False) -> None:
        """Discard live state and receipts before a replacement session can report."""
        if unexpected and self.enabled and self.authenticated and self.status is not None:
            self._retain_display(self.status)
            if self._immediate_retry_available:
                self._immediate_retry_available = False
                self._retry_immediately = True
                self._immediate_retries += 1
        self._stable_since = None
        self._since_send = None
        self._reservation_set_kind = None
        self._lost.set()
        self._activity.set()
        if self._reply is not None and not self._reply.done():
            self._reply.set_result(None)
        self.authenticated = False
        self._connected_since = None
        self.status = None
        self._publish()

    @callback
    def _handle_frame(self, data: bytes) -> None:
        frame = parse_frame(data)
        if isinstance(frame, HandshakeReply):
            if self._reply is not None and not self._reply.done():
                # Set here, not when the loop resumes: a status can follow in the same tick.
                if frame.code == REPLY_AUTHENTICATED:
                    self._mark_authenticated()
                else:
                    self.authenticated = False
                    if frame.code == REPLY_REFUSED:
                        self._clear_display()
                        self._publish()
                self._reply.set_result(frame)
            return
        if frame is None or not self.authenticated:
            return
        self._activity.set()
        if frame.custom_readback:
            return
        now = monotonic()
        if self._stable_since is None:
            self._stable_since = now
        elif now - self._stable_since >= STABLE_STATUS_TIME:
            self._immediate_retry_available = True
        self._clear_display()
        if self._since_send is not None:
            self._since_send.append(frame)
            self._changed.set()
        reset_reservation = (
            self._reservation_set_kind == "off" and frame.off_reservation_active
        ) or (self._reservation_set_kind == "on" and frame.on_reservation_active)
        if reset_reservation:
            self._reservation_set_kind = None
        reservation_changed = self._remember_reservation(frame, reset=reset_reservation)
        if self.status is not None and frame.raw == self.status.raw:
            if reservation_changed:
                self._publish()
            return
        self.status = frame
        self._track_heat_calls(frame)
        self._remember(frame)
        self._publish()

    @callback
    def _track_heat_calls(self, status: MatStatus) -> None:
        """Estimate each side's call for heat from its own temperatures.

        The mat reports no heater state. On an EQM560 status byte 6 (likely the heater's
        water) rose about 20 s after a side fell 2 degrees below its target and fell once the
        side reached it again, so a call starts at target - 2 or below and ends at the target;
        in between it keeps its last state. Bytes 10 and 11 are targets in the heating modes;
        an error frame holds its code there. Error, drain (mode 7; the app reads fast heat
        only from byte 15 of the heating modes), sterilizing and ion care frames are not
        treated as heating and end every call.
        """
        heating_mode = status.mode in (
            MODE_HEAT, MODE_RESERVATION, MODE_SLEEP, MODE_CUSTOM_SLEEP
        )
        sides = (
            (SIDE_LEFT, HEAT_RIGHT_ONLY, status.left_current, status.left_target),
            (SIDE_RIGHT, HEAT_LEFT_ONLY, status.right_current, status.right_target),
        )
        for side, other_only, current, target in sides:
            off = status.state is MatState.OFF or status.heat_type == other_only
            if off or not heating_mode or not status.is_valid_target(target) or current >= target:
                self.heat_calls[side] = False
            elif current <= target - 2:
                self.heat_calls[side] = True

    @callback
    def _remember_reservation(self, status: MatStatus, *, reset: bool = False) -> bool:
        previous = self.reservation
        kind: Literal["off", "on"] | None = (
            "off" if status.off_reservation_active
            else "on" if status.on_reservation_active else None
        )
        if kind is None:
            reservation = None
        else:
            hours = _reservation_hours(
                status.off_reservation_hours if kind == "off" else status.on_reservation_hours
            )
            now = datetime.now(UTC)
            run_time = None if hours is None else now + timedelta(hours=hours)
            if (
                previous is None or previous.kind != kind or reset
                or (
                    hours is not None and previous.last_reported_hours is not None
                    and hours > previous.last_reported_hours
                )
            ):
                reservation = Reservation(kind, hours, hours, run_time)
            else:
                if previous.run_time is not None:
                    run_time = (
                        previous.run_time if run_time is None
                        else min(previous.run_time, run_time)
                    )
                reservation = Reservation(
                    kind, previous.set_hours,
                    previous.last_reported_hours if hours is None else hours,
                    run_time,
                )
        if reservation == previous:
            return False
        self.reservation = reservation
        self._store.async_delay_save(self._payload, 1)
        return True

    @callback
    def _remember(self, status: MatStatus) -> None:
        stored = self.stored_status
        merged = status if status.is_storable else merge_one_side(stored, status)
        if merged is not None and (
            stored is None or _power_on_values(merged) != _power_on_values(stored)
        ):
            self.stored_status = merged
            self._store.async_delay_save(self._payload, 1)

    def diagnostics(self) -> dict[str, Any]:
        now = monotonic()
        status = self.status
        return {
            "connection": "bluetooth_mat",
            "connect_attempts": self._connect_attempts,
            "authenticated_sessions": self._authenticated_sessions,
            "unexpected_disconnects": self._unexpected_disconnects,
            "silence_timeouts": self._silence_timeouts,
            "immediate_retries": self._immediate_retries,
            "connect_failures": self._connect_failures,
            "last_disconnect_reason": self._last_disconnect_reason,
            "last_disconnect_seconds_ago": (
                round(max(0.0, now - self._last_disconnect), 1)
                if self._last_disconnect is not None else None
            ),
            "connected_seconds": (
                round(max(0.0, now - self._connected_since), 1)
                if self.authenticated and self._connected_since is not None else None
            ),
            "last_reconnect_seconds": self._last_reconnect_seconds,
            "link_state": self.link_state,
            "enabled": self.enabled,
            "has_stored_heating_status": self.stored_status is not None,
            "status": None if status is None else status.raw.hex(),
        }

    # Commands. One path: decide once, re-read the state, build at send time, send, confirm,
    # resend.

    async def async_set_temperature(
        self, side: str, temperature: float, hvac_mode: str | None
    ) -> None:
        target = round_half_up(temperature)

        def decide(status: MatStatus, stored: MatStatus | None) -> _Intent | None:
            if hvac_mode == HVAC_OFF:
                return _side_off_intent(status, side)
            if hvac_mode not in (None, HVAC_HEAT):
                raise ServiceValidationError(
                    ERROR_UNSUPPORTED_MODE.format(mode=hvac_mode),
                    translation_domain=DOMAIN,
                    translation_key="ble_mat_unsupported_mode",
                    translation_placeholders={"mode": str(hvac_mode)},
                )
            if status.state is MatState.HEATING:
                return _side_temperature_intent(status, side, target)
            if hvac_mode is None:
                raise ServiceValidationError(
                    ERROR_OFF_TEMPERATURE,
                    translation_domain=DOMAIN,
                    translation_key="ble_mat_off_temperature",
                )
            return _power_on_intent(stored, side, target)

        await self._async_command(decide)

    async def async_set_hvac_mode(self, side: str, hvac_mode: str) -> None:
        def decide(status: MatStatus, stored: MatStatus | None) -> _Intent | None:
            if hvac_mode == HVAC_OFF:
                return _side_off_intent(status, side)
            if hvac_mode != HVAC_HEAT:
                raise ServiceValidationError(
                    ERROR_UNSUPPORTED_MODE.format(mode=hvac_mode),
                    translation_domain=DOMAIN,
                    translation_key="ble_mat_unsupported_mode",
                    translation_placeholders={"mode": str(hvac_mode)},
                )
            if status.state is MatState.HEATING:
                return _side_on_intent(status, stored, side)
            return _power_on_intent(stored, side, None)

        await self._async_command(decide)

    async def async_set_power(self, on: bool) -> None:
        """Turn the whole mat on or off."""

        def decide(status: MatStatus, stored: MatStatus | None) -> _Intent | None:
            if not on:
                return _power_off_intent(status)
            if status.state is MatState.HEATING:
                return None
            return _power_on_intent(stored, None, None)

        await self._async_command(decide, allow_other=not on)

    async def async_set_lock(self, locked: bool) -> None:
        await self._async_command(lambda status, _stored: _lock_intent(status, locked))

    async def async_set_volume(self, volume: int) -> None:
        await self._async_command(lambda status, _stored: _volume_intent(status, volume))

    async def async_set_fast_heat(self, on: bool) -> None:
        await self._async_command(lambda status, _stored: _fast_heat_intent(status, on))

    async def async_run_ion_care(self) -> None:
        await self._async_command(lambda status, _stored: _ion_care_run_intent(status))

    async def async_set_ion_care_period(self, period: int) -> None:
        await self._async_command(
            lambda status, _stored: _ion_care_period_intent(status, period)
        )

    async def async_match_temperature(self, side: str) -> None:
        """Set both sides to `side`'s target."""
        await self._async_command(lambda status, _stored: _match_intent(status, side))

    async def async_set_off_reservation(self, hours: int | None) -> None:
        await self._async_command(
            lambda status, _stored: _off_reservation_intent(status, hours),
            allow_other=True,
        )

    async def async_set_on_reservation(self, hours: int | None) -> None:
        if hours is None:
            await self._async_cancel_on_reservation()
            return
        await self._async_command(
            lambda status, _stored: _on_reservation_intent(
                status, hours, self.on_reservation_temperature
            ),
            allow_other=True,
        )

    async def _async_cancel_on_reservation(self) -> None:
        """Keep cancellation receipts through writes and retries, then turn the mat off."""
        generation = self._generation
        async with self._command_lock:
            self._require_generation(generation)
            status = self.status
            if status is None:
                raise HomeAssistantError(
                    ERROR_NO_LINK,
                    translation_domain=DOMAIN,
                    translation_key="ble_mat_no_link",
                )
            intent = _on_reservation_intent(status, None, 0)
            if intent is None:
                return
            received: list[MatStatus] = []
            self._since_send = received
            try:
                for _ in range(SEND_ATTEMPTS):
                    status = self.status
                    if status is None:
                        raise HomeAssistantError(
                            ERROR_NO_LINK,
                            translation_domain=DOMAIN,
                            translation_key="ble_mat_no_link",
                        )
                    if await self._async_send_and_confirm(
                        intent.send(status), received, generation=generation
                    ):
                        break
                else:
                    raise HomeAssistantError(
                        ERROR_UNCONFIRMED,
                        translation_domain=DOMAIN,
                        translation_key="ble_mat_unconfirmed",
                    )
            finally:
                self._since_send = None

            self._require_generation(generation)
            status = self.status
            if status is None or not _can_power_off(status):
                return
            off = _off_intent(status)
            if off is None:
                return
            for _ in range(SEND_ATTEMPTS):
                status = self.status
                if status is None:
                    raise HomeAssistantError(
                        ERROR_NO_LINK,
                        translation_domain=DOMAIN,
                        translation_key="ble_mat_no_link",
                    )
                if off.holds is not None and not off.holds(status):
                    raise HomeAssistantError(
                        ERROR_UNCONFIRMED,
                        translation_domain=DOMAIN,
                        translation_key="ble_mat_unconfirmed",
                    )
                if await self._async_send_and_confirm(off.send(status), generation=generation):
                    return
            raise HomeAssistantError(
                ERROR_UNCONFIRMED,
                translation_domain=DOMAIN,
                translation_key="ble_mat_unconfirmed",
            )

    async def async_set_sleep(self, on: bool) -> None:
        await self._async_command(
            lambda status, _stored: _sleep_intent(
                status, on, self.left_sleep_hours, self.right_sleep_hours
            ),
            allow_other=True,
        )

    async def async_select_custom_program(self, number: int) -> None:
        async with self._command_lock:
            self.custom_program = number
            self._store.async_delay_save(self._payload, 1)
            self._publish()

    async def async_set_custom_sleep(self, on: bool) -> None:
        if not on and self.status is None:
            if self.display_status is not None:
                raise HomeAssistantError(
                    ERROR_NO_LINK,
                    translation_domain=DOMAIN,
                    translation_key="ble_mat_no_link",
                )
            return
        await self._async_command(
            lambda status, _stored: _custom_sleep_intent(
                status, on, read_program(self.entry.options, str(self.custom_program))
            ),
            allow_other=True,
        )

    async def async_set_on_reservation_temperature(self, value: float) -> None:
        generation = self._generation
        async with self._command_lock:
            self._require_generation(generation)
            status = self.status
            if status is None:
                raise HomeAssistantError(
                    ERROR_NO_LINK,
                    translation_domain=DOMAIN,
                    translation_key="ble_mat_no_link",
                )
            temperature = round_half_up(value)
            if not status.is_valid_target(temperature):
                raise ServiceValidationError(
                    ERROR_RESERVATION_TEMPERATURE,
                    translation_domain=DOMAIN,
                    translation_key="ble_mat_reservation_temperature",
                )
            self.on_reservation_temperature = temperature
            self._store.async_delay_save(self._payload, 1)
            self._publish()

    async def async_set_sleep_hours(self, side: str, hours: int) -> None:
        async with self._command_lock:
            if side == SIDE_LEFT:
                self.left_sleep_hours = hours
            else:
                self.right_sleep_hours = hours
            self._store.async_delay_save(self._payload, 1)
            self._publish()

    async def _async_command(
        self,
        decide: Callable[[MatStatus, MatStatus | None], _Intent | None],
        *,
        allow_other: bool = False,
    ) -> None:
        generation = self._generation
        async with self._command_lock:
            self._require_generation(generation)
            # Read once: a reply to the first send can replace the stored status.
            stored = self.stored_status
            intent: _Intent | None = None
            while True:
                for _ in range(SEND_ATTEMPTS):
                    status = self.status
                    if status is None:
                        raise HomeAssistantError(
                            ERROR_NO_LINK,
                            translation_domain=DOMAIN,
                            translation_key="ble_mat_no_link",
                        )
                    if (
                        intent is not None
                        and intent.holds is not None
                        and not intent.holds(status)
                    ):
                        raise HomeAssistantError(
                            ERROR_UNCONFIRMED,
                            translation_domain=DOMAIN,
                            translation_key="ble_mat_unconfirmed",
                        )
                    if status.state is MatState.OTHER and not allow_other:
                        raise ServiceValidationError(
                            ERROR_OTHER_MODE,
                            translation_domain=DOMAIN,
                            translation_key="ble_mat_other_mode",
                        )
                    if intent is None:
                        intent = decide(status, stored)
                        if intent is None:
                            return
                    if await self._async_send_and_confirm(
                        intent.send(status), generation=generation
                    ):
                        if intent.following is None:
                            return
                        intent = intent.following
                        break
                else:
                    raise HomeAssistantError(
                        ERROR_UNCONFIRMED,
                        translation_domain=DOMAIN,
                        translation_key="ble_mat_unconfirmed",
                    )

    def _require_generation(self, generation: int) -> None:
        if generation != self._generation:
            raise HomeAssistantError(
                ERROR_NO_LINK,
                translation_domain=DOMAIN,
                translation_key="ble_mat_no_link",
            )

    async def _async_send_and_confirm(
        self, send: _Send, cancel_received: list[MatStatus] | None = None,
        *, generation: int,
    ) -> bool:
        self._require_generation(generation)
        if cancel_received is not None and any(send.confirmed(s) for s in cancel_received):
            return True
        try:
            async with asyncio.timeout(SEND_TIMEOUT):
                await transport.async_write(self._client, send.frame)
        except Exception as err:
            self._require_generation(generation)
            _LOGGER.debug("블루투스 매트 전송 실패: %s", type(err).__name__)
            return cancel_received is not None and any(
                send.confirmed(s) for s in cancel_received
            )
        self._require_generation(generation)
        if cancel_received is not None:
            confirmed = await self._async_confirmed(send, cancel_received)
            self._require_generation(generation)
            return confirmed or any(send.confirmed(s) for s in cancel_received)
        # Only a status received from here on can confirm this send.
        received: list[MatStatus] = []
        self._since_send = received
        self._reservation_set_kind = send.reservation_kind
        try:
            confirmed = await self._async_confirmed(send, received)
            self._require_generation(generation)
            return confirmed
        finally:
            self._since_send = None
            self._reservation_set_kind = None

    async def _async_confirmed(self, send: _Send, received: list[MatStatus]) -> bool:
        generation = self._generation
        loop = self.hass.loop
        deadline = loop.time() + CONFIRM_TIMEOUT
        while True:
            self._changed.clear()
            if generation != self._generation or self.status is None:
                return False
            if any(send.confirmed(status) for status in received):
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            try:
                async with asyncio.timeout(remaining):
                    await self._changed.wait()
            except TimeoutError:
                return False


def _parse_stored_status(value: Any) -> MatStatus | None:
    """Read the store's heating status; one that cannot be parsed counts as absent."""
    try:
        status = parse_status(bytes.fromhex(value))
    except (TypeError, ValueError):
        return None
    return status if status is not None and status.is_restorable else None


def _reservation_hours(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 14:
        return value
    return None


def _parse_reservation(value: Any) -> Reservation | None:
    """Older and malformed records count as absent; timestamps must have a time zone."""
    if not isinstance(value, dict) or not {
        "kind", "set_hours", "last_reported_hours", "run_time"
    } <= value.keys():
        return None
    kind = value["kind"]
    if kind not in ("off", "on"):
        return None
    set_hours, last_hours = value["set_hours"], value["last_reported_hours"]
    if any(h is not None and _reservation_hours(h) is None for h in (set_hours, last_hours)):
        return None
    run_time = value["run_time"]
    if run_time is not None:
        if not isinstance(run_time, str):
            return None
        try:
            run_time = datetime.fromisoformat(run_time)
            if run_time.tzinfo is None or run_time.utcoffset() is None:
                return None
            run_time = run_time.astimezone(UTC)
        except (ValueError, OverflowError):
            return None
    return Reservation(kind, set_hours, last_hours, run_time)


def _stored_integer(value: Any, low: int, high: int, default: int) -> int:
    """Only whole numeric values in the storage domain survive a reload."""
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and low <= value <= high
        and int(value) == value
    ):
        return int(value)
    return default


def _power_on_values(status: MatStatus) -> tuple[int, int, int, int, int]:
    """What a power-on takes from the stored status, and the range that validates it."""
    return (
        status.raw[5],
        status.raw[9],
        status.raw[18],
        status.left_target,
        status.right_target,
    )


def _is_heating(status: MatStatus) -> bool:
    return status.state is MatState.HEATING


def _confirms_heating(left: int, right: int) -> Callable[[MatStatus], bool]:
    def confirmed(status: MatStatus) -> bool:
        return (
            status.state is MatState.HEATING
            and status.heat_type == HEAT_BOTH
            and status.left_target == left
            and status.right_target == right
        )

    return confirmed


def _side_on(status: MatStatus, side: str) -> bool:
    return status.left_on if side == SIDE_LEFT else status.right_on


def _other_side(side: str) -> str:
    return SIDE_RIGHT if side == SIDE_LEFT else SIDE_LEFT


def _target_of(status: MatStatus, side: str) -> int:
    return status.left_target if side == SIDE_LEFT else status.right_target


def _targets(side: str, target: int, other: int) -> tuple[int, int]:
    """The (left, right) pair for `side` at `target` and the other side at `other`."""
    return (target, other) if side == SIDE_LEFT else (other, target)


def _side_intent(
    heat_type: int,
    left: int,
    right: int,
    confirmed: Callable[[MatStatus], bool],
) -> _Intent:
    def send(status: MatStatus) -> _Send:
        return _Send(
            build_heating_frame(status, status, left, right, heat_type), confirmed
        )

    return _Intent(send, _is_heating)


def _confirms_heat_type(
    heat_type: int, side: str | None, target: int | None
) -> Callable[[MatStatus], bool]:
    """Confirm byte 5 and, when a side is named, that side's target."""

    def confirmed(status: MatStatus) -> bool:
        if status.state is not MatState.HEATING or status.heat_type != heat_type:
            return False
        return side is None or _target_of(status, side) == target

    return confirmed


def _side_off_intent(status: MatStatus, side: str) -> _Intent | None:
    """Turn off one side; the last side on takes the whole mat off with it."""
    if status.state is not MatState.HEATING or not _side_on(status, side):
        return None
    other = _other_side(side)
    if not _side_on(status, other):
        heat_type = status.heat_type
        return _off_intent(
            status, lambda s: _is_heating(s) and s.heat_type == heat_type
        )
    heat_type = HEAT_RIGHT_ONLY if side == SIDE_LEFT else HEAT_LEFT_ONLY
    left, right = _targets(side, status.min_target, _target_of(status, other))
    return _side_intent(heat_type, left, right, _confirms_heat_type(heat_type, None, None))


def _side_on_intent(
    status: MatStatus, stored: MatStatus | None, side: str
) -> _Intent | None:
    """Turn on one side at its remembered target; nothing to do if it is already on."""
    if _side_on(status, side):
        return None
    target = INITIAL_TARGET if stored is None else _target_of(stored, side)
    return _side_temperature_intent(status, side, target)


def _side_temperature_intent(status: MatStatus, side: str, target: int) -> _Intent:
    """Set one side's target, turning that side on if it is off."""
    other = _other_side(side)
    if _side_on(status, side) and not _side_on(status, other):
        heat_type = status.heat_type
        other_target = status.min_target
    else:
        heat_type = HEAT_BOTH
        other_target = _target_of(status, other)
    left, right = _targets(side, target, other_target)
    return _side_intent(heat_type, left, right, _confirms_heat_type(heat_type, side, target))


def _power_off_intent(status: MatStatus) -> _Intent | None:
    """Turn the whole mat off whenever the power switch is on."""
    if status.state is MatState.OFF:
        return None
    return _Intent(
        lambda latest: _Send(build_off_frame(latest), lambda s: s.state is MatState.OFF)
    )


def _off_intent(
    status: MatStatus, holds: Callable[[MatStatus], bool] | None = None
) -> _Intent | None:
    """Turn off the whole mat."""
    if status.state is MatState.OFF:
        return None
    if not _can_power_off(status):
        raise ServiceValidationError(
            ERROR_OTHER_MODE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_other_mode",
        )
    return _Intent(
        lambda latest: _Send(build_off_frame(latest), lambda s: s.state is MatState.OFF),
        holds if holds is not None else lambda s: s.state is MatState.OFF or _can_power_off(s),
    )


def _can_power_off(status: MatStatus) -> bool:
    return _is_heating(status) or (
        status.power and status.mode in (MODE_RESERVATION, MODE_SLEEP, MODE_CUSTOM_SLEEP)
    )


def _can_set_off_reservation(status: MatStatus, hours: int) -> bool:
    hours_range = range(1, 15) if status.model_code == 3 else range(3, 13)
    return _can_power_off(status) and any(status.selected_sides) and hours in hours_range


def _off_reservation_intent(status: MatStatus, hours: int | None) -> _Intent | None:
    if hours is None:
        if not status.off_reservation_active:
            return None
        return _Intent(
            lambda latest: _Send(
                build_off_reservation_frame(latest, None), lambda s: s.mode == MODE_HEAT
            ),
            lambda s: s.off_reservation_active,
        )
    if not _can_set_off_reservation(status, hours):
        raise ServiceValidationError(
            ERROR_RESERVATION_STATE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_reservation_state",
        )
    return _Intent(
        lambda latest: _Send(
            build_off_reservation_frame(latest, hours), lambda s: s.off_reservation_active,
            "off",
        ),
        lambda s: _can_set_off_reservation(s, hours),
    )


def _on_reservation_intent(
    status: MatStatus, hours: int | None, temperature: int
) -> _Intent | None:
    if hours is None:
        if not status.on_reservation_active:
            return None
        return _Intent(
            lambda latest: _Send(
                build_on_reservation_frame(latest, None, 0),
                lambda s: not s.on_reservation_active,
            ),
            lambda s: s.on_reservation_active,
        )
    if status.mode != MODE_OFF or hours not in range(3, 13):
        raise ServiceValidationError(
            ERROR_RESERVATION_STATE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_reservation_state",
        )
    if not status.is_valid_target(temperature):
        raise ServiceValidationError(
            ERROR_RESERVATION_TEMPERATURE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_reservation_temperature",
        )
    return _Intent(
        lambda latest: _Send(
            build_on_reservation_frame(latest, hours, temperature),
            lambda s: s.on_reservation_active,
            "on",
        ),
        lambda s: s.mode == MODE_OFF and s.is_valid_target(temperature),
    )


def _can_start_sleep(status: MatStatus) -> bool:
    return (
        (
            _is_heating(status)
            or (status.mode in (MODE_RESERVATION, MODE_CUSTOM_SLEEP) and status.power)
        )
        and any(status.selected_sides)
    )


def _sleep_targets_in_range(status: MatStatus) -> bool:
    bounds = status.sleep_range
    if bounds is None:
        return False
    left_on, right_on = status.selected_sides
    low, high = bounds
    return (not left_on or low <= status.left_target <= high) and (
        not right_on or low <= status.right_target <= high
    )


def _sleep_intent(
    status: MatStatus, on: bool, left_hours: int, right_hours: int
) -> _Intent | None:
    if not on:
        if not status.sleep_running:
            return None
        return _Intent(
            lambda latest: _Send(
                build_sleep_frame(latest, 0, 0, False), lambda s: s.mode != MODE_SLEEP
            ),
            lambda s: s.sleep_running,
        )
    if status.sleep_running:
        return None
    if not _can_start_sleep(status):
        raise ServiceValidationError(
            ERROR_SLEEP_STATE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_sleep_state",
        )
    if not _sleep_targets_in_range(status):
        raise ServiceValidationError(
            ERROR_SLEEP_TEMPERATURE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_sleep_temperature",
        )
    left_on, right_on = status.selected_sides
    left = left_hours if left_on else 0xFF
    right = right_hours if right_on else 0xFF
    heat_type = status.heat_type
    return _Intent(
        lambda latest: _Send(
            build_sleep_frame(latest, left, right, True), lambda s: s.mode == MODE_SLEEP
        ),
        lambda s: (
            _can_start_sleep(s)
            and s.heat_type == heat_type
            and _sleep_targets_in_range(s)
        ),
    )


def _powered_custom(status: MatStatus) -> bool:
    return status.mode == MODE_CUSTOM_SLEEP and status.power


def _custom_sleep_intent(
    status: MatStatus, on: bool, program: CustomProgram | None
) -> _Intent | None:
    if not on:
        if not status.custom_sleep_running:
            return None
        return _Intent(
            lambda latest: _Send(
                build_custom_sleep_stop_frame(latest), lambda s: s.mode == MODE_HEAT
            ),
            lambda s: s.custom_sleep_running,
        )
    if status.custom_sleep_running:
        return None
    if not status.has_extras or not _can_power_off(status) or not any(status.selected_sides):
        raise ServiceValidationError(
            ERROR_CUSTOM_STATE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_custom_state",
        )
    if program is None:
        raise ServiceValidationError(
            ERROR_CUSTOM_PROGRAM,
            translation_domain=DOMAIN,
            translation_key="ble_mat_custom_program",
        )
    if any(
        not status.is_valid_target(section["temperature"])
        for sections in (program["left"], program["right"])
        for section in sections
    ):
        raise ServiceValidationError(
            ERROR_CUSTOM_TEMPERATURE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_custom_temperature",
        )
    left, right = status.selected_sides
    if (program["left"] and not left) or (program["right"] and not right):
        raise ServiceValidationError(
            ERROR_CUSTOM_SIDE_OFF,
            translation_domain=DOMAIN,
            translation_key="ble_mat_custom_side_off",
        )
    heat_type = (
        HEAT_BOTH
        if program["left"] and program["right"]
        else HEAT_LEFT_ONLY if program["left"] else HEAT_RIGHT_ONLY
    )

    def half_intent(half: int, sections: list[Section], state: int) -> _Intent:
        return _Intent(
            lambda latest: _Send(
                build_custom_sleep_frame(latest, heat_type, half, sections),
                lambda s: _powered_custom(s) and s.raw[14] == state,
            ),
            _powered_custom,
        )

    first = (
        half_intent(1, program["left"], 1)
        if program["left"] else half_intent(2, program["right"], 2)
    )
    return _Intent(
        first.send,
        lambda s: (
            _can_power_off(s)
            and (not program["left"] or s.selected_sides[0])
            and (not program["right"] or s.selected_sides[1])
        ),
        half_intent(2, program["right"], 3) if program["left"] and program["right"] else None,
    )


def _both_sides_on_intent(
    stored: MatStatus | None, left: int, right: int
) -> _Intent:
    """Heat both sides; byte 9 comes from the stored status, else from the live one."""

    def send(status: MatStatus) -> _Send:
        source = status if stored is None else stored
        return _Send(
            build_heating_frame(status, source, left, right), _confirms_heating(left, right)
        )

    return _Intent(send)


def _one_side_on_intent(stored: MatStatus | None, side: str, target: int) -> _Intent:
    """Heat only `side`, the other side's byte at the minimum of the frame that supplies it."""
    heat_type = HEAT_LEFT_ONLY if side == SIDE_LEFT else HEAT_RIGHT_ONLY
    confirmed = _confirms_heat_type(heat_type, side, target)

    def send(status: MatStatus) -> _Send:
        source = status if stored is None else stored
        left, right = _targets(side, target, source.min_target)
        return _Send(build_heating_frame(status, source, left, right, heat_type), confirmed)

    return _Intent(send)


def _power_on_intent(
    stored: MatStatus | None, side: str | None, target: int | None
) -> _Intent:
    """Power on from off: the last state, or for a thermostat whose side was off, that side.

    `side` is None for the 전원 switch. `target` replaces the side's remembered target.
    """
    if stored is None:
        if side is None:
            return _both_sides_on_intent(None, INITIAL_TARGET, INITIAL_TARGET)
        return _one_side_on_intent(
            None, side, INITIAL_TARGET if target is None else target
        )
    if side is not None and not _side_on(stored, side):
        return _one_side_on_intent(
            stored, side, _target_of(stored, side) if target is None else target
        )
    if stored.heat_type == HEAT_BOTH:
        left = target if side == SIDE_LEFT and target is not None else stored.left_target
        right = target if side == SIDE_RIGHT and target is not None else stored.right_target
        return _both_sides_on_intent(stored, left, right)
    on_side = SIDE_LEFT if stored.heat_type == HEAT_LEFT_ONLY else SIDE_RIGHT
    return _one_side_on_intent(
        stored, on_side, _target_of(stored, on_side) if target is None else target
    )


def _require_heating(status: MatStatus) -> None:
    if status.state is not MatState.HEATING:
        raise ServiceValidationError(
            ERROR_NOT_HEATING,
            translation_domain=DOMAIN,
            translation_key="ble_mat_not_heating",
        )


def _lock_intent(status: MatStatus, locked: bool) -> _Intent | None:
    """Change the lock bit in the frame of the state the mat is in."""
    if status.state is not MatState.HEATING and status.mode != MODE_OFF:
        raise ServiceValidationError(
            ERROR_LOCK_STATE,
            translation_domain=DOMAIN,
            translation_key="ble_mat_lock_state",
        )
    if status.lock == locked:
        return None

    def confirmed(latest: MatStatus) -> bool:
        return latest.lock == locked

    if status.state is MatState.HEATING:
        return _Intent(
            lambda latest: _Send(
                build_heating_frame(
                    latest,
                    latest,
                    latest.left_target,
                    latest.right_target,
                    latest.heat_type,
                    locked,
                ),
                confirmed,
            ),
            _is_heating,
        )
    return _Intent(
        lambda latest: _Send(build_off_lock_frame(latest, locked), confirmed),
        lambda latest: latest.mode == MODE_OFF,
    )


def _volume_intent(status: MatStatus, volume: int) -> _Intent | None:
    _require_heating(status)
    if status.volume == volume:
        return None
    return _Intent(
        lambda latest: _Send(
            build_volume_frame(latest, volume), lambda s: s.volume == volume
        ),
        _is_heating,
    )


def _fast_heat_intent(status: MatStatus, on: bool) -> _Intent | None:
    _require_heating(status)
    if status.fast_heat_running == on:
        return None
    return _Intent(
        lambda latest: _Send(
            build_fast_heat_frame(latest, on), lambda s: s.fast_heat_running == on
        ),
        _is_heating,
    )


def _ion_care_run_intent(status: MatStatus) -> _Intent | None:
    _require_heating(status)
    if status.ion_care_running:
        return None
    return _Intent(
        lambda latest: _Send(
            build_ion_care_frame(latest, latest.ion_care_period, True),
            lambda s: s.ion_care_running,
        ),
        lambda latest: _is_heating(latest) and not latest.ion_care_running,
    )


def _ion_care_period_intent(status: MatStatus, period: int) -> _Intent | None:
    _require_heating(status)
    if status.ion_care_period == period:
        return None
    start = not status.ion_care_running
    return _Intent(
        lambda latest: _Send(
            build_ion_care_frame(latest, period, start),
            lambda s: s.ion_care_period == period,
        ),
        _is_heating,
    )


def _match_intent(status: MatStatus, side: str) -> _Intent:
    """Set both sides to `side`'s target, whether or not they already match."""
    if not _side_on(status, side):
        raise ServiceValidationError(
            ERROR_SIDE_OFF,
            translation_domain=DOMAIN,
            translation_key="ble_mat_side_off",
        )
    target = _target_of(status, side)
    confirmed = _confirms_heating(target, target)
    return _Intent(
        lambda latest: _Send(
            build_heating_frame(latest, latest, target, target), confirmed
        ),
        lambda latest: _side_on(latest, side),
    )
