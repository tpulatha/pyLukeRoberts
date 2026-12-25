"""Control Luke Roberts lamps over Bluetooth Low Energy."""

from __future__ import annotations

import asyncio
import logging
import warnings
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from bleak import BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from .const import (
    API_V1,
    API_V2,
    API_V7,
    CHARACTERISTIC_UUID,
    COMMAND_PREFIX,
    CURRENTSCENE_UUID,
    FIRMWARE_REVISION_UUID,
    HARDWARE_REVISION_UUID,
    IMMEDIATE_LIGHT_DOWNLIGHT,
    IMMEDIATE_LIGHT_UPLIGHT,
    MANUFACTURER_NAME_UUID,
    MAX_KELVIN,
    MAX_SAFE_BRIGHTNESS,
    MAX_SCENE_NAME_BYTES,
    MIN_KELVIN,
    MODEL_NUMBER_UUID,
    OPCODE_ADJUST_COLOR_TEMPERATURE,
    OPCODE_BRIGHTNESS,
    OPCODE_COLOR_TEMPERATURE,
    OPCODE_IMMEDIATE_LIGHT,
    OPCODE_NEXT_SCENE_BY_BRIGHTNESS,
    OPCODE_PING,
    OPCODE_QUERY_SCENE,
    OPCODE_RELATIVE_BRIGHTNESS,
    OPCODE_SELECT_SCENE,
    SCENE_DEFAULT,
    SCENE_LIST_END,
    SCENE_OFF,
    SERIAL_NUMBER_UUID,
    SERVICE_UUID,
    SOFTWARE_REVISION_UUID,
    STATUS_OK,
    STATUS_UUID,
)
from .exceptions import (
    LukeRobertsConnectionError,
    LukeRobertsError,
    LukeRobertsInvalidVersionError,
    error_for_status,
)

_LOGGER = logging.getLogger(__name__)

# Lamps terminate connections 6.0 s after the last command (measured; the vendor
# document says 8 s). Disconnect safely before that, but keep the connection for
# a while rather than paying the reconnect cost per command.
DISCONNECT_DELAY = 4.0

# How long to wait for the indication carrying a command's status code.
# Queries (scene list, ping) need the payload, so a missing answer is an error.
# For plain commands the write itself was already acknowledged by the lamp,
# so a missing status indication is only logged.
RESPONSE_TIMEOUT = 5.0
COMMAND_RESPONSE_TIMEOUT = 2.0

# Upper bound for a single GATT operation (subscribe, write, read).
GATT_TIMEOUT = 10.0

# The lamp confirms an Immediate Light command sent less than about 0.3 s after
# Off, but drops it. After 0.5 s it always worked.
OFF_SETTLE_TIME = 0.5

# Default ATT MTU 23 leaves 20 bytes of payload per indication.
_DEFAULT_MTU_PAYLOAD = 20
_QUERY_SCENE_HEADER = 3

# Length of the status bytes in STATUS_UUID and in the answer to ping V7.
_STATUS_LENGTH = 8

_CONNECTION_ERRORS = (BleakError, OSError, EOFError, asyncio.TimeoutError)


class _DroppedBeforeAckError(BleakError):
    """The connection dropped before the lamp acknowledged a write."""


@dataclass(frozen=True)
class Scene:
    """A light scene configured on the lamp."""

    id: int
    name: str


@dataclass(frozen=True)
class LampState:
    """Immutable snapshot of what is known about the lamp.

    ``brightness`` (percent, whole lamp) and ``kelvin`` (downlight) are None
    when the lamp does not report them.
    """

    is_on: bool
    current_scene_id: int
    current_scene_name: str | None
    scenes: tuple[Scene, ...]
    brightness: int | None = None
    kelvin: int | None = None


@dataclass(frozen=True)
class _LightStatus:
    """Decoded status bytes; every field is None if the lamp has no valid ones."""

    is_on: bool | None = None
    brightness: int | None = None
    kelvin: int | None = None

    @classmethod
    def from_bytes(cls, raw: bytes) -> _LightStatus:
        """Decode the status bytes, which are little endian unlike the commands.

        Bytes 0..3 are constant, 4..5 Kelvin, 6 percent, 7 on flag. The lamp
        can answer with FF bytes, so implausible data means "unknown".
        """
        if len(raw) < _STATUS_LENGTH or raw[6] > 100 or raw[7] > 1:
            return cls()
        return cls(
            is_on=raw[7] == 1,
            brightness=raw[6],
            kelvin=int.from_bytes(raw[4:6], byteorder="little"),
        )


@dataclass(frozen=True)
class LampInfo:
    """Contents of the lamp's Device Information Service; absent fields are None."""

    manufacturer: str | None = None
    model: str | None = None
    serial_number: str | None = None
    hardware_version: str | None = None
    firmware_version: str | None = None
    software_version: str | None = None


_DEVICE_INFO_CHARACTERISTICS = {
    "manufacturer": MANUFACTURER_NAME_UUID,
    "model": MODEL_NUMBER_UUID,
    "serial_number": SERIAL_NUMBER_UUID,
    "hardware_version": HARDWARE_REVISION_UUID,
    "firmware_version": FIRMWARE_REVISION_UUID,
    "software_version": SOFTWARE_REVISION_UUID,
}


@dataclass(frozen=True)
class Uplight:
    """Uplight sub-packet of the Immediate Light command (raw wire ranges).

    Colored light: hue in degrees 0..360, saturation 0..255, brightness 0..255.
    White light: use ``Uplight.white(kelvin, brightness)``; on the wire the
    saturation is 0 and the hue field carries the color temperature.

    A colored packet with saturation 0 is rejected, because the lamp would read
    the scaled hue as a color temperature. Use ``white()`` instead.
    """

    hue: float
    saturation: int
    brightness: int
    kelvin: int | None = None

    @classmethod
    def white(cls, kelvin: int, brightness: int) -> Uplight:
        """White uplight at a color temperature of 2700..4000 K."""
        return cls(hue=0, saturation=0, brightness=brightness, kelvin=kelvin)

    def __post_init__(self) -> None:
        if not 0 <= self.hue <= 360:
            raise ValueError("Hue value must be between 0 and 360 degrees.")
        _check_byte("Saturation", self.saturation)
        _check_byte("Brightness", self.brightness)
        if self.kelvin is not None:
            _check_kelvin(self.kelvin)
            if self.saturation != 0:
                raise ValueError("White uplight requires saturation 0.")
        elif self.saturation == 0:
            raise ValueError("Saturation 0 is white: use Uplight.white() instead.")

    def to_bytes(self) -> bytes:
        if self.kelvin is not None:
            return bytes([0]) + as_bytes(self.kelvin) + bytes([self.brightness])
        return (
            bytes([self.saturation]) + hue_to_bytes(self.hue) + bytes([self.brightness])
        )


@dataclass(frozen=True)
class Downlight:
    """Downlight sub-packet of the Immediate Light command (raw wire ranges).

    kelvin: 2700..4000, brightness: 0..255.
    """

    kelvin: int
    brightness: int

    def __post_init__(self) -> None:
        _check_kelvin(self.kelvin)
        _check_byte("Brightness", self.brightness)

    def to_bytes(self) -> bytes:
        return as_bytes(self.kelvin) + bytes([self.brightness])


async def find_lamp(timeout: float = 10.0) -> BLEDevice | None:
    """Scan for the first lamp advertising the Luke Roberts control service.

    Returns None if no lamp is found within ``timeout`` seconds.
    """

    def filter_function(
        device: BLEDevice, advertisement_data: AdvertisementData
    ) -> bool:
        return SERVICE_UUID in advertisement_data.service_uuids

    return await BleakScanner.find_device_by_filter(
        filter_function,
        timeout=timeout,
        service_uuids=[SERVICE_UUID],
    )


async def discover_lamps(timeout: float = 10.0) -> list[BLEDevice]:
    """Scan for ``timeout`` seconds and return every Luke Roberts lamp found."""
    found = await BleakScanner.discover(
        timeout=timeout, return_adv=True, service_uuids=[SERVICE_UUID]
    )
    return [
        device
        for device, advertisement in found.values()
        if SERVICE_UUID in advertisement.service_uuids
    ]


def hue_to_bytes(hue: float) -> bytes:
    """Convert a hue in degrees (0-360) to the 16-bit wire format (0-65535)."""
    if not 0 <= hue <= 360:
        raise ValueError("Hue value must be between 0 and 360 degrees.")
    return as_bytes(int((hue / 360) * 65535))


def as_bytes(value: int) -> bytes:
    return value.to_bytes(length=2, byteorder="big")


def percent_as_byte(value: int) -> bytes:
    """Scale a percentage (0-100) to a single byte (0-255)."""
    if not 0 <= value <= 100:
        raise ValueError("Percentage value must be between 0 and 100.")
    return int((value / 100) * 255).to_bytes(length=1, byteorder="big")


def _decode_scene_name(raw: bytes) -> str:
    """Decode a scene name, dropping a multi-byte character cut off by the MTU."""
    try:
        name = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        if err.reason == "unexpected end of data":
            raw = raw[: err.start]
        name = raw.decode("utf-8", errors="replace")
    return name.rstrip("\x00")


def _check_byte(label: str, value: int) -> None:
    if not 0 <= value <= 0xFF:
        raise ValueError(f"{label} must be between 0 and 255.")


def _check_kelvin(kelvin: int) -> None:
    if not MIN_KELVIN <= kelvin <= MAX_KELVIN:
        raise ValueError(
            f"Color temperature must be between {MIN_KELVIN} and {MAX_KELVIN} K."
        )


def _check_duration(duration_ms: int) -> None:
    if not 0 <= duration_ms <= 0xFFFF:
        raise ValueError("Duration must be between 0 and 65535 ms.")


class LuvoLamp:
    """Control a Luke Roberts Luvo lamp over Bluetooth Low Energy.

    Connections are established on demand with bleak-retry-connector and kept
    open for ``disconnect_delay`` seconds after the last operation, so bursts
    of commands reuse one connection. The lamp itself drops the connection
    6 seconds after the last command.

    All GATT traffic is serialized: only one command is in flight at a time,
    and the idle timer is paused while an operation runs. Every command's
    status indication is checked; error codes raise a subclass of
    ``LukeRobertsResponseError``. Transport failures raise
    ``LukeRobertsConnectionError``.
    """

    def __init__(
        self,
        lamp: BLEDevice,
        advertisement_data: AdvertisementData | None = None,
        *,
        ble_device_callback: Callable[[], BLEDevice | None] | None = None,
        disconnect_delay: float = DISCONNECT_DELAY,
    ) -> None:
        """Initialize the lamp object.

        ``ble_device_callback`` is called on every (re)connect attempt to get
        the freshest BLEDevice, e.g. the best Bluetooth proxy path in Home
        Assistant. It may return None, in which case the last known device is
        used.
        """
        self._scenes: list[Scene] = []
        self._current_scene: int = SCENE_OFF
        self._status = _LightStatus()
        self._ping_v7_supported = True
        self._off_selected_at: float | None = None  # event loop time
        self._ble_device = lamp
        self._advertisement_data = advertisement_data
        self._ble_device_callback = ble_device_callback
        self._disconnect_delay = disconnect_delay
        self._client: BleakClientWithServiceCache | None = None
        self._lock = asyncio.Lock()
        self._idle_timer: asyncio.TimerHandle | None = None
        self._idle_task: asyncio.Task[None] | None = None
        self._pending: asyncio.Future[bytes] | None = None
        self._pending_min_length = 1
        self._expected_disconnect = False
        self._warned_missing_status = False
        self._status_overdue = False
        self._device_info: LampInfo | None = None

    # --- properties ------------------------------------------------------

    @property
    def address(self) -> str:
        """Bluetooth address of the lamp."""
        return str(self._ble_device.address)

    @property
    def name(self) -> str:
        """Name of the lamp, falling back to its address."""
        return str(self._ble_device.name or self._ble_device.address)

    @property
    def is_connected(self) -> bool:
        """Whether a BLE connection to the lamp is currently open."""
        return self._client is not None and self._client.is_connected

    @property
    def is_on(self) -> bool:
        """Whether the lamp is on, as last reported or based on the scene."""
        if self._status.is_on is not None:
            return self._status.is_on
        return self._current_scene != SCENE_OFF

    @property
    def scenes(self) -> list[Scene]:
        """Scenes read from the lamp by the last scene list refresh."""
        return list(self._scenes)

    @property
    def current_scene_id(self) -> int:
        """Id of the current scene, as last read or set."""
        return self._current_scene

    @property
    def current_scene_name(self) -> str | None:
        """Name of the current scene, or None if it is not in the scene list."""
        for scene in self._scenes:
            if scene.id == self._current_scene:
                return scene.name
        return None

    @property
    def device_info(self) -> LampInfo | None:
        """Device information; None until ``read_device_info()`` has run."""
        return self._device_info

    @property
    def state(self) -> LampState:
        """Immutable snapshot of the known lamp state."""
        return LampState(
            is_on=self.is_on,
            current_scene_id=self._current_scene,
            current_scene_name=self.current_scene_name,
            scenes=tuple(self._scenes),
            brightness=self._status.brightness,
            kelvin=self._status.kelvin,
        )

    def set_ble_device_and_advertisement_data(
        self, lamp: BLEDevice, advertisement_data: AdvertisementData | None
    ) -> None:
        """Update the BLE device, e.g. from a newer advertisement."""
        self._ble_device = lamp
        self._advertisement_data = advertisement_data

    # --- connection handling ---------------------------------------------

    async def connect(self) -> None:
        """Connect to the lamp.

        The connection closes automatically after the idle delay.
        """
        async with self._operation():
            try:
                await self._connect_locked()
            except _CONNECTION_ERRORS as err:
                await self._safe_disconnect_locked()
                raise LukeRobertsConnectionError(
                    f"Connecting to lamp {self.address} failed: {err!r}"
                ) from err

    async def disconnect(self) -> None:
        """Disconnect from the lamp. Transport errors are logged, not raised."""
        async with self._lock:
            await self._safe_disconnect_locked()

    async def stop(self) -> None:
        """Disconnect and cancel all pending background work."""
        await self.disconnect()
        if self._idle_task is not None and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    async def __aenter__(self) -> LuvoLamp:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.stop()

    @asynccontextmanager
    async def _operation(self, idle_delay: float | None = None) -> AsyncIterator[None]:
        """Serialize GATT access and pause the idle timer while it runs."""
        async with self._lock:
            self._cancel_idle_timer()
            try:
                yield
            finally:
                if self.is_connected:
                    self._arm_idle_timer(
                        self._disconnect_delay if idle_delay is None else idle_delay
                    )

    def _get_ble_device(self) -> BLEDevice:
        if self._ble_device_callback is not None:
            device = self._ble_device_callback()
            if device is not None:
                self._ble_device = device
        return self._ble_device

    async def _connect_locked(self) -> BleakClientWithServiceCache:
        """Return an open connection, establishing one if necessary."""
        if self._client is not None and self._client.is_connected:
            return self._client
        _LOGGER.debug("Connecting to the lamp [%s]", self.address)
        self._expected_disconnect = False
        client = await establish_connection(
            BleakClientWithServiceCache,
            self._get_ble_device(),
            self.name,
            disconnected_callback=self._handle_disconnect,
            ble_device_callback=self._get_ble_device,
        )
        self._client = client
        self._status_overdue = False
        try:
            await asyncio.wait_for(
                client.start_notify(CHARACTERISTIC_UUID, self._on_indication),
                GATT_TIMEOUT,
            )
        except BaseException:
            await self._safe_disconnect_locked()
            raise
        return client

    def _cancel_idle_timer(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _arm_idle_timer(self, delay: float) -> None:
        self._cancel_idle_timer()
        self._idle_timer = asyncio.get_running_loop().call_later(
            delay, self._on_idle_timeout
        )

    def _on_idle_timeout(self) -> None:
        self._idle_timer = None
        self._idle_task = asyncio.get_running_loop().create_task(
            self._idle_disconnect()
        )

    async def _idle_disconnect(self) -> None:
        """Disconnect after the idle timeout unless an operation re-armed it."""
        async with self._lock:
            if self._idle_timer is not None:
                return
            _LOGGER.debug("Idle timeout, disconnecting the lamp [%s]", self.address)
            await self._safe_disconnect_locked()

    def _handle_disconnect(self, client: BleakClientWithServiceCache) -> None:
        """Bleak calls this when the connection drops, from either side."""
        if client is not self._client:
            return
        if not self._expected_disconnect:
            _LOGGER.debug("Lamp [%s] disconnected", self.address)
        self._cancel_idle_timer()
        self._client = None
        if self._pending is not None and not self._pending.done():
            self._pending.set_exception(BleakError("Lamp disconnected"))

    async def _disconnect_locked(self) -> None:
        self._cancel_idle_timer()
        client = self._client
        self._client = None
        if client is not None and client.is_connected:
            self._expected_disconnect = True
            _LOGGER.debug("Disconnecting the lamp [%s]", self.address)
            await asyncio.wait_for(client.disconnect(), GATT_TIMEOUT)

    async def _safe_disconnect_locked(self) -> None:
        try:
            await self._disconnect_locked()
        except Exception:
            _LOGGER.debug(
                "Error disconnecting the lamp [%s]", self.address, exc_info=True
            )

    # --- GATT exchange ---------------------------------------------------

    def _on_indication(self, _sender: Any, data: bytearray) -> None:
        pending = self._pending
        if pending is None or pending.done():
            _LOGGER.debug(
                "Unexpected indication %s from [%s]", data.hex(","), self.address
            )
            return
        if data and data[0] == STATUS_OK and len(data) < self._pending_min_length:
            # A success status too short to be the awaited answer: the late
            # status of an earlier command. Keep waiting for the real answer.
            _LOGGER.debug(
                "Ignoring stale status %s from [%s]", data.hex(","), self.address
            )
            return
        pending.set_result(bytes(data))

    async def _exchange_locked(
        self, command: bytes, *, require_response: bool, min_length: int = 1
    ) -> bytes | None:
        """Write a command and return its response indication.

        Must be called inside ``_operation()``.
        """
        if self._status_overdue:
            # The missing status of the previous command could still arrive and
            # be taken as the answer to this one. A new connection rules it out.
            await self._safe_disconnect_locked()
        try:
            client = await self._connect_locked()
            try:
                data = await self._write_and_wait(
                    client, command, require_response, min_length=min_length
                )
            except _DroppedBeforeAckError:
                _LOGGER.debug("Connection dropped, sending again [%s]", self.address)
                await self._safe_disconnect_locked()
                client = await self._connect_locked()
                data = await self._write_and_wait(
                    client, command, require_response, min_length=min_length
                )
        except _CONNECTION_ERRORS as err:
            await self._safe_disconnect_locked()
            raise LukeRobertsConnectionError(
                f"Communication with lamp {self.address} failed: {err!r}"
            ) from err
        except asyncio.CancelledError:
            await self._safe_disconnect_locked()
            raise
        if data is None:
            return None
        if not data:
            raise LukeRobertsError("Empty response from lamp")
        if data[0] != STATUS_OK:
            raise error_for_status(data[0])
        return data

    async def _write_and_wait(
        self,
        client: BleakClientWithServiceCache,
        command: bytes,
        require_response: bool,
        *,
        min_length: int = 1,
    ) -> bytes | None:
        future: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._pending = future
        self._pending_min_length = min_length
        try:
            _LOGGER.debug("Sending %s to [%s]", command.hex(","), self.address)
            try:
                await asyncio.wait_for(
                    client.write_gatt_char(
                        char_specifier=CHARACTERISTIC_UUID, data=command, response=True
                    ),
                    GATT_TIMEOUT,
                )
            except _CONNECTION_ERRORS as err:
                if client.is_connected:
                    raise
                raise _DroppedBeforeAckError(repr(err)) from err
            timeout = RESPONSE_TIMEOUT if require_response else COMMAND_RESPONSE_TIMEOUT
            try:
                data = await asyncio.wait_for(future, timeout)
            except asyncio.TimeoutError:
                if require_response:
                    raise
                self._status_overdue = True
                if not self._warned_missing_status:
                    self._warned_missing_status = True
                    _LOGGER.warning(
                        "Lamp [%s] did not send a status indication for %s; "
                        "assuming success",
                        self.address,
                        command.hex(","),
                    )
                return None
        finally:
            if future.done() and not future.cancelled():
                # Mark as retrieved: nobody awaits it if the write itself failed.
                future.exception()
            self._pending = None
            self._pending_min_length = 1
        _LOGGER.debug("Response %s from [%s]", data.hex(","), self.address)
        return data

    async def _read_characteristic_locked(self, uuid: str, what: str) -> bytes:
        try:
            client = await self._connect_locked()
            return bytes(
                await asyncio.wait_for(client.read_gatt_char(uuid), GATT_TIMEOUT)
            )
        except _CONNECTION_ERRORS as err:
            await self._safe_disconnect_locked()
            raise LukeRobertsConnectionError(
                f"Reading the {what} from {self.address} failed: {err!r}"
            ) from err
        except asyncio.CancelledError:
            await self._safe_disconnect_locked()
            raise

    async def _read_current_scene_locked(self) -> None:
        raw = await self._read_characteristic_locked(CURRENTSCENE_UUID, "current scene")
        self._set_current_scene(int.from_bytes(raw, byteorder="big", signed=False))

    async def _read_state_locked(self) -> None:
        """Read the current scene and the status bytes.

        The status comes from ping V7: as an API command it also detects a
        security code. Lamps without V7 get a plain ping and a read instead.
        """
        await self._read_current_scene_locked()
        raw = b""
        if self._ping_v7_supported:
            try:
                data = await self._exchange_locked(
                    bytes([COMMAND_PREFIX, API_V7, OPCODE_PING]),
                    require_response=True,
                )
            except LukeRobertsInvalidVersionError:
                self._ping_v7_supported = False
            else:
                assert data is not None
                raw = data[1:]
        if not self._ping_v7_supported:
            await self._ping_locked()
            client = self._client
            if (
                client is not None
                and client.services.get_characteristic(STATUS_UUID) is not None
            ):
                raw = await self._read_characteristic_locked(STATUS_UUID, "status")
        self._status = _LightStatus.from_bytes(raw)

    def _set_current_scene(self, scene_id: int) -> None:
        if scene_id != self._current_scene:
            self._status = _LightStatus()  # belongs to the previous scene
        self._current_scene = scene_id

    async def _send_locked(self, *payload: int) -> None:
        await self._exchange_locked(
            bytes([COMMAND_PREFIX, *payload]), require_response=False
        )

    async def _command(self, *payload: int) -> None:
        """Send a command that changes the light and read the state back."""
        async with self._operation():
            await self._send_locked(*payload)
            await self._read_state_locked()

    # --- queries -----------------------------------------------------------

    async def ping(self) -> int:
        """Test the connection and return the highest supported API version.

        Raises LukeRobertsForbiddenError if a security code is set.
        """
        async with self._operation():
            return await self._ping_locked()

    async def _ping_locked(self) -> int:
        try:
            data = await self._exchange_locked(
                bytes([COMMAND_PREFIX, API_V2, OPCODE_PING]),
                require_response=True,
            )
        except LukeRobertsInvalidVersionError:
            await self._exchange_locked(
                bytes([COMMAND_PREFIX, API_V1, OPCODE_PING]),
                require_response=True,
            )
            return API_V1
        assert data is not None
        return data[1] if len(data) > 1 else API_V2

    async def read_device_info(self) -> LampInfo:
        """Read manufacturer, model and version strings from the lamp.

        Characteristics the lamp does not expose are left as None.
        """
        values: dict[str, str | None] = {}
        async with self._operation():
            try:
                client = await self._connect_locked()
                for field, uuid in _DEVICE_INFO_CHARACTERISTICS.items():
                    if client.services.get_characteristic(uuid) is None:
                        continue
                    raw = await asyncio.wait_for(
                        client.read_gatt_char(uuid), GATT_TIMEOUT
                    )
                    text = bytes(raw).decode("utf-8", errors="replace")
                    values[field] = text.strip("\x00 \t\r\n") or None
            except _CONNECTION_ERRORS as err:
                await self._safe_disconnect_locked()
                raise LukeRobertsConnectionError(
                    f"Reading device information from {self.address} failed: {err!r}"
                ) from err
            except asyncio.CancelledError:
                await self._safe_disconnect_locked()
                raise
        self._device_info = LampInfo(**values)
        return self._device_info

    async def update(
        self, *, refresh_scenes: bool = False, disconnect_after: bool = False
    ) -> LampState:
        """Refresh the current scene and status, and the scene list if needed.

        The scene list is read on the first call or when ``refresh_scenes`` is
        set. With ``disconnect_after`` the connection is closed right away
        instead of being held for further commands; use this for polling so
        the lamp stays available to the Luke Roberts app.
        """
        async with self._operation(idle_delay=0 if disconnect_after else None):
            if refresh_scenes or not self._scenes:
                await self._query_scenes_locked()
            await self._read_state_locked()
        return self.state

    async def update_scenes(self) -> None:
        """Read the list of configured scenes from the lamp."""
        async with self._operation():
            await self._query_scenes_locked()

    async def _query_scenes_locked(self) -> None:
        scenes: list[Scene] = []
        queried_id = SCENE_OFF
        _LOGGER.debug("Read scenes from Lamp [%s]", self.address)
        while True:
            data = await self._exchange_locked(
                bytes([COMMAND_PREFIX, API_V1, OPCODE_QUERY_SCENE, queried_id]),
                require_response=True,
                min_length=_QUERY_SCENE_HEADER,
            )
            assert data is not None
            if len(data) < _QUERY_SCENE_HEADER:
                raise LukeRobertsError(f"Malformed scene response {data.hex(',')}")
            next_id = data[2]
            raw_name = data[_QUERY_SCENE_HEADER:]
            name = _decode_scene_name(raw_name)
            if (
                len(data) == _DEFAULT_MTU_PAYLOAD
                and len(raw_name) < MAX_SCENE_NAME_BYTES
            ):
                _LOGGER.debug("Scene name %r may be truncated by the default MTU", name)
            scenes.append(Scene(id=queried_id, name=name))
            _LOGGER.debug(
                "Scene id %s name %s (next id 0x%02x)", queried_id, name, next_id
            )
            if next_id == SCENE_LIST_END:
                break
            if any(scene.id == next_id for scene in scenes):
                raise LukeRobertsError("Scene list from lamp contains a loop")
            queried_id = next_id
        self._scenes = scenes

    async def update_current_scene(self) -> None:
        """Read only the current scene id; ``update()`` also reads the status."""
        _LOGGER.debug("Read current scene from Lamp [%s]", self.address)
        async with self._operation():
            await self._read_current_scene_locked()

    def get_current_scene(self, getid: bool = False) -> int | str:
        """Get the current scene id or name.

        Deprecated: use ``current_scene_id`` and ``current_scene_name``.
        """
        warnings.warn(
            "get_current_scene() is deprecated, use current_scene_id or "
            "current_scene_name",
            DeprecationWarning,
            stacklevel=2,
        )
        if getid:
            return self._current_scene
        name = self.current_scene_name
        if name is None:
            raise ValueError(f"Scene ID {self._current_scene} not found in scene list.")
        return name

    # --- scenes, brightness and color temperature ------------------------------

    async def activate(
        self,
        scene_id: int | None = None,
        *,
        brightness: int | None = None,
        kelvin: int | None = None,
    ) -> LampState:
        """Select a scene, brightness and color temperature as one unit.

        ``scene_id`` 0xFF selects the power-on default scene, ``brightness`` is
        in percent (100 is sent as 99, see ``MAX_SAFE_BRIGHTNESS``), ``kelvin``
        is 2700..4000. Omitted values are left to the lamp.

        The commands are sent back to back, because the lamp can fall back to
        its default scene if anything happens in between. Then the state is
        read back. If it differs from the request, everything is sent once
        more; if that does not help either, ``LukeRobertsError`` is raised.
        """
        if scene_id is None and brightness is None and kelvin is None:
            raise ValueError("Nothing to activate.")
        if scene_id is not None and not 0 <= scene_id <= 0xFF:
            raise ValueError("Scene id must be between 0 and 255.")
        if brightness is not None:
            if not 0 <= brightness <= 100:
                raise ValueError("Percentage value must be between 0 and 100.")
            brightness = min(brightness, MAX_SAFE_BRIGHTNESS)
        if kelvin is not None:
            _check_kelvin(kelvin)
        if scene_id == SCENE_OFF and not (brightness is None and kelvin is None):
            raise ValueError("The Off scene has no brightness or color temperature.")
        _LOGGER.debug(
            "Activating scene=%s brightness=%s kelvin=%s on [%s]",
            scene_id,
            brightness,
            kelvin,
            self.address,
        )
        async with self._operation():
            for _attempt in range(2):
                if scene_id is not None:
                    await self._select_scene_locked(scene_id)
                if brightness is not None:
                    await self._send_locked(API_V1, OPCODE_BRIGHTNESS, brightness)
                if kelvin is not None:
                    await self._send_locked(
                        API_V1, OPCODE_COLOR_TEMPERATURE, *as_bytes(kelvin)
                    )
                await self._read_state_locked()
                wrong = self._differences(scene_id, brightness, kelvin)
                if not wrong:
                    return self.state
                _LOGGER.debug("Lamp [%s] reports %s", self.address, wrong)
        raise LukeRobertsError(
            f"Lamp {self.address} did not take over the requested state: {wrong}"
        )

    async def _select_scene_locked(self, scene_id: int) -> None:
        await self._send_locked(API_V2, OPCODE_SELECT_SCENE, scene_id)
        if scene_id == SCENE_OFF:
            self._off_selected_at = asyncio.get_running_loop().time()
        # A selection reverts all changes, so the old status is void.
        if scene_id == SCENE_DEFAULT:
            # That id is only known to the lamp, but it is never Off.
            self._status = _LightStatus(is_on=True)
        else:
            self._status = _LightStatus()
            self._set_current_scene(scene_id)

    def _differences(
        self, scene_id: int | None, brightness: int | None, kelvin: int | None
    ) -> str:
        """Describe where the state read back differs from the request."""
        status = self._status
        if brightness == 0 and status.brightness == 1:
            brightness = 1  # the lamp turns 0 % into 1 %
        checks = (
            ("scene", None if scene_id == SCENE_DEFAULT else scene_id),
            ("brightness", brightness),
            ("kelvin", kelvin),
        )
        reported = {
            "scene": self._current_scene,
            "brightness": status.brightness,
            "kelvin": status.kelvin,
        }
        return ", ".join(
            f"{name} {reported[name]} instead of {wanted}"
            for name, wanted in checks
            if wanted is not None and reported[name] not in (None, wanted)
        )

    async def switch_off(self) -> None:
        """Switch off the lamp."""
        _LOGGER.debug("Switching off Lamp [%s]", self.address)
        await self.select_scene(SCENE_OFF)

    async def switch_on(self) -> None:
        """Switch on the lamp with the default scene."""
        _LOGGER.debug("Switching on Lamp [%s]", self.address)
        await self.select_scene(SCENE_DEFAULT)

    async def select_scene(self, scene_id: int) -> None:
        """Select a scene; 0xFF selects the power-on default scene."""
        await self.activate(scene_id)

    async def next_scene_by_brightness(self, direction: int) -> None:
        """Select the next (1) or previous (-1) scene.

        Named after the vendor document. Lamps were seen to follow the order of
        the scene list instead of the brightness, and to stop at both ends.
        """
        if direction not in (-1, 1):
            raise ValueError("Direction must be -1 or 1.")
        await self._command(
            API_V2,
            OPCODE_NEXT_SCENE_BY_BRIGHTNESS,
            *direction.to_bytes(1, byteorder="big", signed=True),
        )

    # --- light adjustments ---------------------------------------------------

    async def set_immediate_light(
        self,
        uplight: Uplight | None = None,
        downlight: Downlight | None = None,
        duration_ms: int = 0,
    ) -> None:
        """Modify uplight and/or downlight of the current scene in one command.

        Changes are lost on power-down; with ``duration_ms`` > 0 the scene
        reverts after that time.

        Shortly after switching off, this waits until the lamp is ready for it.
        """
        if uplight is None and downlight is None:
            raise ValueError("At least one of uplight and downlight is required.")
        _check_duration(duration_ms)
        flags = 0
        payload = b""
        if uplight is not None:
            flags |= IMMEDIATE_LIGHT_UPLIGHT
            payload += uplight.to_bytes()
        if downlight is not None:
            flags |= IMMEDIATE_LIGHT_DOWNLIGHT
            payload += downlight.to_bytes()
        _LOGGER.debug(
            "Immediate light up=%s down=%s on [%s]", uplight, downlight, self.address
        )
        async with self._operation():
            if self._off_selected_at is not None:
                ready_at = self._off_selected_at + OFF_SETTLE_TIME
                delay = ready_at - asyncio.get_running_loop().time()
                if delay > 0:
                    await asyncio.sleep(delay)
            await self._send_locked(
                API_V1, OPCODE_IMMEDIATE_LIGHT, flags, *as_bytes(duration_ms), *payload
            )
            await self._read_state_locked()

    async def set_hue(
        self, hue: float, saturation: int, brightness: int, duration_ms: int = 0
    ) -> None:
        """Set the uplight color as HSB in percent, optionally reverting.

        Saturation 0 is rejected; use ``set_uplight_white()`` for white.
        """
        uplight = Uplight(
            hue=hue,
            saturation=percent_as_byte(saturation)[0],
            brightness=percent_as_byte(brightness)[0],
        )
        await self.set_immediate_light(uplight=uplight, duration_ms=duration_ms)

    async def set_uplight_white(
        self, kelvin: int, brightness: int, duration_ms: int = 0
    ) -> None:
        """Set the uplight to white: color temperature and brightness (percent)."""
        uplight = Uplight.white(
            kelvin=kelvin, brightness=percent_as_byte(brightness)[0]
        )
        await self.set_immediate_light(uplight=uplight, duration_ms=duration_ms)

    async def set_downlight(
        self, kelvin: int, brightness: int, duration_ms: int = 0
    ) -> None:
        """Set downlight color temperature and brightness (percent)."""
        downlight = Downlight(kelvin=kelvin, brightness=percent_as_byte(brightness)[0])
        await self.set_immediate_light(downlight=downlight, duration_ms=duration_ms)

    async def set_color_temperature(self, kelvin: int) -> None:
        """Set the color temperature of the current scene in Kelvin.

        Changes the downlight and a white uplight; a colored uplight stays.
        """
        await self.activate(kelvin=kelvin)

    async def adjust_color_temperature(self, delta_kelvin: int) -> None:
        """Shift the downlight color temperature; the lamp clamps the result."""
        if not -0x8000 <= delta_kelvin <= 0x7FFF:
            raise ValueError("Kelvin increment must fit a signed 16-bit integer.")
        await self._command(
            API_V2,
            OPCODE_ADJUST_COLOR_TEMPERATURE,
            *delta_kelvin.to_bytes(2, byteorder="big", signed=True),
        )

    async def set_brightness(self, brightness: int) -> None:
        """Set the brightness of the whole lamp in percent (0-100).

        100 is sent as 99, see ``MAX_SAFE_BRIGHTNESS``. After 0 the lamp
        reports 1; use ``switch_off()`` to switch it off. A lamp that is off
        comes on with its default scene.
        """
        await self.activate(brightness=brightness)

    async def set_relative_brightness(self, brightness: int) -> None:
        """Adjust the brightness of the current scene by a relative percentage.

        Values between -100 and 100; the lamp clamps the result to 0-100%.
        The result can be 100 %, which after dimming can switch the downlight
        off (see ``MAX_SAFE_BRIGHTNESS``). Prefer ``set_brightness()``.
        """
        if not -100 <= brightness <= 100:
            raise ValueError("Percentage value must be between -100 and 100.")
        _LOGGER.debug("Adjusting brightness by %s%% on [%s]", brightness, self.address)
        await self._command(
            API_V2,
            OPCODE_RELATIVE_BRIGHTNESS,
            *brightness.to_bytes(length=1, byteorder="big", signed=True),
        )


def __getattr__(name: str) -> Any:
    if name == "LUVOLAMP":
        warnings.warn(
            "LUVOLAMP is deprecated, use LuvoLamp", DeprecationWarning, stacklevel=2
        )
        return LuvoLamp
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
