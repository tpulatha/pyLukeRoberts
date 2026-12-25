"""Tests for the Luke Roberts BLE protocol implementation.

Every expected command is taken verbatim from docs/LR BT API v1.6.pdf. The
``client`` fixture simulates the lamp: each write is answered with an
indication on the external API characteristic, like the real device does.
"""

from __future__ import annotations

import asyncio
import gc
import logging
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from bleak.exc import BleakError

import pylukeroberts
from pylukeroberts import (
    Downlight,
    LampInfo,
    LukeRobertsConnectionError,
    LukeRobertsError,
    LukeRobertsForbiddenError,
    LukeRobertsInvalidIdError,
    LuvoLamp,
    Scene,
    Uplight,
    discover_lamps,
    find_lamp,
)
from pylukeroberts import pylukeroberts as module
from pylukeroberts.const import (
    CHARACTERISTIC_UUID,
    CURRENTSCENE_UUID,
    FIRMWARE_REVISION_UUID,
    HARDWARE_REVISION_UUID,
    MANUFACTURER_NAME_UUID,
    MODEL_NUMBER_UUID,
    SERIAL_NUMBER_UUID,
    SERVICE_UUID,
    SOFTWARE_REVISION_UUID,
    STATUS_UUID,
)
from pylukeroberts.pylukeroberts import as_bytes, hue_to_bytes, percent_as_byte

PING_V7 = bytes([0xA0, 0x07, 0x00])


def status_bytes(kelvin: int, percent: int, on: int) -> bytes:
    return b"\x88\xf4\x18\x71" + kelvin.to_bytes(2, "little") + bytes([percent, on])


Responder = Callable[[bytes], "bytes | None"]


class FakeLamp:
    """Answers writes with indications after an optional latency."""

    def __init__(self) -> None:
        self.responses: dict[bytes, bytes | None] = {
            bytes([0xA0, 0x02, 0x00]): b"\x00\x08"
        }
        self.responder: Responder | None = None
        self.latency = 0.0
        self.connection = 0
        self.current_scene = 0
        self.default_scene: int | None = None  # None: FF keeps the scene
        self.log: list[tuple[float, str]] = []  # loop time, "write"/"read" + data
        self.brightness = 60
        self.kelvin = 3000
        self.part_lit = False
        self.raw_status: bytes | None = None  # overrides the computed status
        self.device_info: dict[str, bytes] = {}
        self.client = MagicMock()
        self.client.address = "AA:BB:CC:DD:EE:FF"
        self.client.is_connected = True
        self.client.disconnect = AsyncMock(side_effect=self._disconnect)
        self.client.write_gatt_char = AsyncMock(side_effect=self._write)
        self.client.read_gatt_char = AsyncMock(side_effect=self._read)
        self.client.start_notify = AsyncMock()
        self.client.stop_notify = AsyncMock()
        self.client.services.get_characteristic = MagicMock(
            side_effect=lambda uuid: (
                object() if uuid in self.device_info or uuid == STATUS_UUID else None
            )
        )

    def status(self) -> bytes:
        if self.raw_status is not None:
            return self.raw_status
        on = self.part_lit or self.current_scene != 0
        return status_bytes(self.kelvin, self.brightness, int(on))

    async def _disconnect(self) -> None:
        self.client.is_connected = False
        self.connection += 1

    def _execute(self, data: bytes) -> None:
        """Change the simulated state like the real lamp does."""
        if data[1:3] == b"\x02\x05":
            self.part_lit = False
            if data[3] != 0xFF:
                self.current_scene = data[3]
            elif self.default_scene is not None:
                self.current_scene = self.default_scene
        elif data[1:3] == b"\x01\x03":
            self.brightness = max(data[3], 1)  # the lamp turns 0 into 1
        elif data[1:3] == b"\x01\x04":
            self.kelvin = int.from_bytes(data[3:5], "big")
        elif data[1:3] == b"\x01\x02" and self.current_scene == 0:
            self.part_lit = True

    def _record(self, entry: str) -> None:
        self.log.append((asyncio.get_running_loop().time(), entry))

    async def _read(self, uuid: str) -> bytearray:
        self._record(f"read {uuid[:8]}")
        if uuid in self.device_info:
            return bytearray(self.device_info[uuid])
        if uuid == STATUS_UUID:
            return bytearray(self.status())
        assert uuid == CURRENTSCENE_UUID
        return bytearray([self.current_scene])

    async def _write(self, char_specifier: str, data: bytes, response: bool) -> None:
        assert char_specifier == CHARACTERISTIC_UUID
        assert response is True
        data = bytes(data)
        if data == PING_V7 and data not in self.responses:
            answer = b"\x00" + self.status()
        elif self.responder is not None:
            answer = self.responder(data)
        else:
            answer = self.responses.get(data, b"\x00")
        self._record(f"write {data.hex()}")
        if answer is None or answer[:1] == b"\x00":
            self._execute(data)
        if answer is None:
            return
        callback = self.client.start_notify.call_args.args[1]
        loop = asyncio.get_running_loop()
        connection = self.connection

        def indicate() -> None:
            if connection == self.connection:  # nothing arrives after a disconnect
                callback(None, bytearray(answer))

        loop.call_later(self.latency, indicate)

    def written(self) -> list[bytes]:
        return [
            bytes(call.kwargs["data"])
            for call in self.client.write_gatt_char.call_args_list
        ]


@pytest.fixture
def fake() -> FakeLamp:
    return FakeLamp()


@pytest.fixture
def client(fake: FakeLamp) -> MagicMock:
    return fake.client


@pytest.fixture
def device() -> MagicMock:
    device = MagicMock()
    device.address = "AA:BB:CC:DD:EE:FF"
    device.name = "Luvo"
    return device


@pytest.fixture
def establish(client):
    def fresh_connection(*args, **kwargs):
        client.is_connected = True
        return client

    with patch(
        "pylukeroberts.pylukeroberts.establish_connection",
        new=AsyncMock(side_effect=fresh_connection),
    ) as establish:
        yield establish


@pytest.fixture
async def lamp(establish, device):
    lamp = LuvoLamp(device)
    lamp.establish_mock = establish
    yield lamp
    await lamp.stop()


def scene_chain(fake: FakeLamp, scenes: dict[int, tuple[int, bytes]]) -> None:
    """Answer Query Scene for id -> (next id, name bytes)."""
    for scene_id, (next_id, name) in scenes.items():
        fake.responses[bytes([0xA0, 0x01, 0x01, scene_id])] = (
            bytes([0x00, 0x01, next_id]) + name
        )


# --- helpers ---------------------------------------------------------------


def test_hue_to_bytes_range():
    assert hue_to_bytes(0) == b"\x00\x00"
    assert hue_to_bytes(360) == b"\xff\xff"
    with pytest.raises(ValueError):
        hue_to_bytes(361)
    with pytest.raises(ValueError):
        hue_to_bytes(-1)


def test_percent_as_byte_range():
    assert percent_as_byte(0) == b"\x00"
    assert percent_as_byte(100) == b"\xff"
    with pytest.raises(ValueError):
        percent_as_byte(101)
    with pytest.raises(ValueError):
        percent_as_byte(-1)


def test_as_bytes_is_big_endian():
    assert as_bytes(0x62D7) == b"\x62\xd7"


def test_version_comes_from_package_metadata():
    from importlib.metadata import version

    assert pylukeroberts.__version__ == version("pylukeroberts")


def test_luvolamp_alias_is_deprecated():
    with pytest.warns(DeprecationWarning):
        assert pylukeroberts.LUVOLAMP is LuvoLamp
    with pytest.warns(DeprecationWarning):
        assert module.LUVOLAMP is LuvoLamp


def test_packet_validation():
    with pytest.raises(ValueError):
        Uplight(hue=400, saturation=0, brightness=0)
    with pytest.raises(ValueError):
        Uplight(hue=0, saturation=256, brightness=0)
    with pytest.raises(ValueError):
        Downlight(kelvin=2000, brightness=0)
    with pytest.raises(ValueError):
        Downlight(kelvin=3000, brightness=-1)


# --- connection management ---------------------------------------------------


async def test_connection_is_reused_and_subscribed_once(lamp, client):
    await lamp.set_brightness(10)
    await lamp.set_brightness(20)
    lamp.establish_mock.assert_awaited_once()
    client.start_notify.assert_awaited_once()
    assert client.start_notify.call_args.args[0] == CHARACTERISTIC_UUID
    client.disconnect.assert_not_awaited()
    assert lamp.is_connected


async def test_ble_device_callback_is_used(establish, device):
    newer = MagicMock(address=device.address, name="Luvo")
    lamp = LuvoLamp(device, ble_device_callback=lambda: newer)
    await lamp.set_brightness(10)
    assert establish.call_args.args[1] is newer
    assert establish.call_args.kwargs["ble_device_callback"]() is newer
    await lamp.stop()


async def test_idle_timer_armed_after_command(lamp):
    await lamp.set_brightness(10)
    assert lamp._idle_timer is not None


async def test_idle_disconnect_after_delay(establish, device, client):
    lamp = LuvoLamp(device, disconnect_delay=0.01)
    await lamp.set_brightness(10)
    await asyncio.sleep(0.05)
    client.disconnect.assert_awaited_once()
    assert not lamp.is_connected


async def test_idle_timer_paused_during_long_scene_query(establish, device, fake):
    """Regression: the idle timer used to fire in the middle of a scene query."""
    lamp = LuvoLamp(device, disconnect_delay=0.02)
    fake.latency = 0.01
    scene_chain(
        fake,
        {i: (i + 1 if i < 9 else 0xFF, f"S{i}".encode()) for i in range(10)},
    )
    await lamp.update_scenes()  # takes ~0.1 s, five times the idle delay
    assert len(lamp.scenes) == 10
    fake.client.disconnect.assert_not_awaited()
    await lamp.stop()


async def test_stop_disconnects_and_cancels_timer(lamp, client):
    await lamp.set_brightness(10)
    await lamp.stop()
    client.disconnect.assert_awaited_once()
    assert lamp._idle_timer is None
    assert not lamp.is_connected


async def test_context_manager_stops_lamp(establish, device, client):
    async with LuvoLamp(device) as lamp:
        await lamp.set_brightness(10)
        assert lamp.is_connected
    client.disconnect.assert_awaited_once()
    assert not lamp.is_connected


async def test_reconnects_after_external_disconnect(lamp, client):
    await lamp.set_brightness(10)
    lamp._handle_disconnect(client)  # lamp dropped the link (idle)
    assert not lamp.is_connected
    await lamp.set_brightness(20)
    assert lamp.establish_mock.await_count == 2
    assert client.start_notify.await_count == 2


async def test_write_failure_raises_connection_error(lamp, client):
    client.write_gatt_char.side_effect = BleakError("gatt error")
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.set_brightness(10)
    client.disconnect.assert_awaited_once()
    assert not lamp.is_connected


async def test_connect_failure_raises_connection_error(lamp):
    lamp.establish_mock.side_effect = BleakError("not found")
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.set_brightness(10)


async def test_connect_maps_transport_errors(lamp):
    lamp.establish_mock.side_effect = BleakError("nope")
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.connect()


async def test_disconnect_and_stop_swallow_transport_errors(lamp, client):
    await lamp.set_brightness(10)
    client.disconnect.side_effect = BleakError("gone")
    await lamp.disconnect()
    assert not lamp.is_connected
    await lamp.set_brightness(20)
    assert lamp.is_connected
    client.disconnect.side_effect = BleakError("gone")
    await lamp.stop()


async def test_disconnect_while_waiting_for_response(lamp, fake, client):
    fake.responses[bytes([0xA0, 0x02, 0x00])] = None  # never answers

    async def drop_soon():
        await asyncio.sleep(0.01)
        lamp._handle_disconnect(client)

    task = asyncio.create_task(drop_soon())
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.ping()
    await task


async def test_idle_disconnect_swallows_transport_errors(lamp, client):
    await lamp.set_brightness(10)
    client.disconnect.side_effect = OSError("dbus went away")
    lamp._cancel_idle_timer()
    await lamp._idle_disconnect()
    client.disconnect.assert_awaited_once()


async def test_hung_disconnect_times_out(lamp, client, monkeypatch, caplog):
    monkeypatch.setattr(module, "GATT_TIMEOUT", 0.05)

    async def hang():
        await asyncio.sleep(3600)

    await lamp.set_brightness(10)
    client.disconnect.side_effect = hang
    with caplog.at_level(logging.DEBUG):
        await asyncio.wait_for(lamp.disconnect(), 1)
    assert any("Error disconnecting" in r.message for r in caplog.records)
    await lamp.set_brightness(20)  # the lock was released
    client.disconnect.side_effect = None  # keeps the teardown fast


@pytest.mark.parametrize("late_status", [b"\xfc", b"\x00"])
async def test_late_status_is_not_taken_as_answer_to_next_command(
    lamp, fake, client, monkeypatch, late_status
):
    monkeypatch.setattr(module, "COMMAND_RESPONSE_TIMEOUT", 0.05)
    first = bytes([0xA0, 0x01, 0x03, 10])
    fake.responses[first] = late_status
    fake.latency = 0.08  # arrives when the next command is already waiting
    async with lamp._operation():
        await lamp._send_locked(*first[1:])
        fake.latency = 0.045
        answer = await lamp._exchange_locked(
            bytes([0xA0, 0x02, 0x00]), require_response=True
        )
    assert answer == b"\x00\x08"
    client.disconnect.assert_awaited_once()
    assert lamp.establish_mock.await_count == 2


async def test_status_without_data_is_unknown(lamp, fake):
    fake.responses[PING_V7] = b"\x00"
    await lamp.select_scene(3)
    assert lamp.state.brightness is None
    assert lamp.is_on


async def test_switch_on_accepted_but_read_back_fails(lamp, client):
    await lamp.switch_off()
    client.read_gatt_char.side_effect = BleakError("boom")
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.switch_on()
    assert lamp.is_on


async def test_disconnect_during_write_leaves_no_unretrieved_exception(lamp, client):
    unhandled = []
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: unhandled.append(context["message"])
    )

    async def drop(**kwargs):
        client.is_connected = False
        lamp._handle_disconnect(client)
        raise BleakError("disconnected")

    client.write_gatt_char.side_effect = drop
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.set_brightness(10)
    gc.collect()
    await asyncio.sleep(0)
    assert unhandled == []


def test_idle_delay_is_shorter_than_the_lamps():
    # The lamp disconnects 6.0 s after the last command.
    assert module.DISCONNECT_DELAY == 4.0


async def test_command_is_sent_again_if_connection_drops_before_ack(lamp, fake, client):
    await lamp.set_brightness(10)

    async def drop_once(**kwargs):
        client.write_gatt_char.side_effect = fake._write
        client.is_connected = False
        lamp._handle_disconnect(client)
        raise BleakError("disconnected")

    client.write_gatt_char.side_effect = drop_once
    await lamp.set_brightness(20)
    command = bytes([0xA0, 0x01, 0x03, 20])
    assert fake.written()[2:] == [command, command, PING_V7]
    assert lamp.establish_mock.await_count == 2


async def test_command_is_sent_again_only_once(lamp, fake, client):
    async def drop(**kwargs):
        client.is_connected = False
        raise BleakError("disconnected")

    client.write_gatt_char.side_effect = drop
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.set_brightness(20)
    assert len(fake.written()) == 2


async def test_acknowledged_command_is_not_sent_again(lamp, fake, client):
    fake.responses[bytes([0xA0, 0x01, 0x03, 20])] = None

    async def acknowledge_then_drop(**kwargs):
        client.is_connected = False
        asyncio.get_running_loop().call_soon(lamp._handle_disconnect, client)

    client.write_gatt_char.side_effect = acknowledge_then_drop
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.set_brightness(20)
    assert len(fake.written()) == 1


# --- status codes --------------------------------------------------------------


async def test_forbidden_status_raises(lamp, fake, client):
    fake.responses[bytes([0xA0, 0x01, 0x03, 10])] = b"\xfc"
    with pytest.raises(LukeRobertsForbiddenError) as err:
        await lamp.set_brightness(10)
    assert err.value.status == 0xFC
    # a rejected command is not a transport problem: keep the connection
    client.disconnect.assert_not_awaited()


async def test_missing_status_is_tolerated_and_warned_once(lamp, fake, caplog):
    fake.responder = lambda data: None
    with (
        patch.object(module, "COMMAND_RESPONSE_TIMEOUT", 0.01),
        caplog.at_level(logging.WARNING),
    ):
        await lamp.set_brightness(10)
        await lamp.set_brightness(20)
    assert sum("status indication" in r.message for r in caplog.records) == 1


async def test_concurrent_commands_are_serialized(lamp, fake):
    """Regression: a command reply used to be parsed as a scene response."""
    fake.latency = 0.005
    scene_chain(
        fake,
        {0: (3, b"Off"), 3: (7, b"Lesen"), 7: (0xFF, b"Entspannen")},
    )
    await asyncio.gather(
        lamp.update_scenes(), lamp.set_brightness(50), lamp.select_scene(3)
    )
    assert [s.name for s in lamp.scenes] == ["Off", "Lesen", "Entspannen"]
    assert lamp.current_scene_id == 3


# --- commands on the wire ----------------------------------------------------


async def test_select_scene(lamp, fake):
    await lamp.select_scene(12)
    # 05 Select Scene: A0 02 05 II
    assert fake.written() == [bytes([0xA0, 0x02, 0x05, 12]), PING_V7]
    assert lamp.is_on
    assert lamp.current_scene_id == 12


async def test_select_unknown_scene_raises(lamp, fake):
    fake.responses[bytes([0xA0, 0x02, 0x05, 99])] = b"\x84"
    with pytest.raises(LukeRobertsInvalidIdError):
        await lamp.select_scene(99)


async def test_switch_off_and_on_reads_default_scene(lamp, fake):
    await lamp.switch_off()
    assert not lamp.is_on
    fake.current_scene = 4
    await lamp.switch_on()
    assert lamp.is_on
    assert lamp.current_scene_id == 4  # read back, not left stale
    assert fake.written() == [
        bytes([0xA0, 0x02, 0x05, 0x00]),
        PING_V7,
        bytes([0xA0, 0x02, 0x05, 0xFF]),
        PING_V7,
    ]


async def test_select_scene_invalid_id_does_not_connect(lamp):
    with pytest.raises(ValueError):
        await lamp.select_scene(256)
    lamp.establish_mock.assert_not_awaited()


async def test_next_scene_by_brightness(lamp, fake):
    fake.current_scene = 5
    await lamp.next_scene_by_brightness(-1)
    await lamp.next_scene_by_brightness(1)
    # 06 Next Scene by Brightness: A0 02 06 DD, DD signed
    assert fake.written() == [
        bytes([0xA0, 0x02, 0x06, 0xFF]),
        PING_V7,
        bytes([0xA0, 0x02, 0x06, 0x01]),
        PING_V7,
    ]
    assert lamp.current_scene_id == 5
    with pytest.raises(ValueError):
        await lamp.next_scene_by_brightness(2)


async def test_set_brightness_sends_raw_percent(lamp, fake):
    await lamp.set_brightness(50)
    await lamp.set_brightness(100)
    # 03 Modify Brightness: A0 01 03 PP with PP in percent, 100 is sent as 99
    assert fake.written() == [
        bytes([0xA0, 0x01, 0x03, 50]),
        PING_V7,
        bytes([0xA0, 0x01, 0x03, 99]),
        PING_V7,
    ]


async def test_set_brightness_0_accepts_the_1_percent_the_lamp_reports(lamp, fake):
    await lamp.set_brightness(0)
    assert fake.written() == [bytes([0xA0, 0x01, 0x03, 0]), PING_V7]  # not repeated
    assert lamp.state.brightness == 1


async def test_set_brightness_invalid_does_not_connect(lamp):
    with pytest.raises(ValueError):
        await lamp.set_brightness(150)
    lamp.establish_mock.assert_not_awaited()


async def test_set_relative_brightness_uses_v2_and_twos_complement(lamp, fake):
    await lamp.set_relative_brightness(-40)
    await lamp.set_relative_brightness(60)
    # 08 Relative Brightness: A0 02 08 PP with PP as 8-bit two's complement
    assert fake.written() == [
        bytes([0xA0, 0x02, 0x08, 0xD8]),
        PING_V7,
        bytes([0xA0, 0x02, 0x08, 0x3C]),
        PING_V7,
    ]
    with pytest.raises(ValueError):
        await lamp.set_relative_brightness(101)


async def test_set_color_temperature(lamp, fake):
    await lamp.set_color_temperature(3000)
    # 04 Modify Color Temperature: A0 01 04 KK KK
    assert fake.written() == [bytes([0xA0, 0x01, 0x04, 0x0B, 0xB8]), PING_V7]
    with pytest.raises(ValueError):
        await lamp.set_color_temperature(2000)


async def test_adjust_color_temperature(lamp, fake):
    await lamp.adjust_color_temperature(-300)
    await lamp.adjust_color_temperature(500)
    # 07 Adjust Color Temperature: A0 02 07 KK KK, signed increment
    assert fake.written() == [
        bytes([0xA0, 0x02, 0x07, 0xFE, 0xD4]),
        PING_V7,
        bytes([0xA0, 0x02, 0x07, 0x01, 0xF4]),
        PING_V7,
    ]
    with pytest.raises(ValueError):
        await lamp.adjust_color_temperature(40000)


async def test_set_hue(lamp, fake):
    await lamp.set_hue(hue=180, saturation=100, brightness=50, duration_ms=1000)
    # 02 Immediate Light, uplight packet: A0 01 02 01 DD DD SS HH HH BB
    assert fake.written() == [
        bytes([0xA0, 0x01, 0x02, 0x01, 0x03, 0xE8, 0xFF, 0x7F, 0xFF, 0x7F]),
        PING_V7,
    ]


async def test_set_hue_invalid_does_not_connect(lamp):
    with pytest.raises(ValueError):
        await lamp.set_hue(hue=361, saturation=0, brightness=0)
    with pytest.raises(ValueError):
        await lamp.set_hue(hue=0, saturation=0, brightness=0, duration_ms=70000)
    lamp.establish_mock.assert_not_awaited()


async def test_immediate_light_white_uplight(lamp, fake):
    await lamp.set_immediate_light(uplight=Uplight.white(3000, 255))
    # saturation 00, hue field carries 3000 K = 0B B8
    assert fake.written() == [
        bytes([0xA0, 0x01, 0x02, 0x01, 0x00, 0x00, 0x00, 0x0B, 0xB8, 0xFF]),
        PING_V7,
    ]


async def test_set_uplight_white(lamp, fake):
    await lamp.set_uplight_white(2700, 50)
    assert fake.written() == [
        bytes([0xA0, 0x01, 0x02, 0x01, 0x00, 0x00, 0x00, 0x0A, 0x8C, 0x7F]),
        PING_V7,
    ]


def test_colored_uplight_with_saturation_0_is_rejected():
    # the lamp would read the scaled hue as a color temperature
    with pytest.raises(ValueError, match=r"Uplight\.white\(\)"):
        Uplight(hue=30, saturation=0, brightness=255)


async def test_set_hue_with_saturation_0_does_not_connect(lamp):
    with pytest.raises(ValueError, match=r"Uplight\.white\(\)"):
        await lamp.set_hue(hue=30, saturation=0, brightness=50)
    lamp.establish_mock.assert_not_awaited()


def test_white_uplight_validation():
    with pytest.raises(ValueError):
        Uplight.white(5000, 10)
    with pytest.raises(ValueError):
        Uplight(hue=10, saturation=5, brightness=5, kelvin=3000)


async def test_set_uplight_white_invalid_does_not_connect(lamp):
    with pytest.raises(ValueError):
        await lamp.set_uplight_white(kelvin=5000, brightness=50)
    with pytest.raises(ValueError):
        await lamp.set_uplight_white(kelvin=3000, brightness=101)
    with pytest.raises(ValueError):
        await lamp.set_uplight_white(kelvin=3000, brightness=50, duration_ms=70000)
    lamp.establish_mock.assert_not_awaited()


async def test_set_downlight(lamp, fake):
    await lamp.set_downlight(kelvin=3000, brightness=50)
    # 02 Immediate Light, downlight packet: A0 01 02 02 DD DD KK KK BB
    assert fake.written() == [
        bytes([0xA0, 0x01, 0x02, 0x02, 0x00, 0x00, 0x0B, 0xB8, 0x7F]),
        PING_V7,
    ]


async def test_set_downlight_invalid_does_not_connect(lamp):
    with pytest.raises(ValueError):
        await lamp.set_downlight(kelvin=5000, brightness=50)
    with pytest.raises(ValueError):
        await lamp.set_downlight(kelvin=3000, brightness=101)
    with pytest.raises(ValueError):
        await lamp.set_downlight(kelvin=3000, brightness=50, duration_ms=70000)
    lamp.establish_mock.assert_not_awaited()


async def test_immediate_light_both_packets_in_one_command(lamp, fake):
    await lamp.set_immediate_light(
        uplight=Uplight(hue=0, saturation=255, brightness=128),
        downlight=Downlight(kelvin=2700, brightness=255),
        duration_ms=0,
    )
    # flags 03: uplight packet first, then downlight packet
    assert fake.written() == [
        bytes([160, 1, 2, 3, 0, 0, 255, 0, 0, 128, 10, 140, 255]),
        PING_V7,
    ]
    with pytest.raises(ValueError):
        await lamp.set_immediate_light()


# --- activate() ----------------------------------------------------------------


async def test_activate_sends_everything_before_reading(lamp, fake):
    fake.default_scene = 4
    state = await lamp.activate(0xFF, brightness=100, kelvin=3000)
    assert [entry for _, entry in fake.log] == [
        "write a00205ff",
        "write a0010363",  # 100 is sent as 99
        "write a001040bb8",
        "read 44092844",
        "write a00700",
    ]
    assert state == lamp.state
    assert (state.current_scene_id, state.brightness, state.kelvin) == (4, 99, 3000)
    assert state.is_on


async def test_activate_sends_only_what_is_requested(lamp, fake):
    await lamp.activate(kelvin=2700)
    await lamp.activate(3, brightness=0)
    assert fake.written() == [
        bytes([0xA0, 0x01, 0x04, 0x0A, 0x8C]),
        PING_V7,
        bytes([0xA0, 0x02, 0x05, 3]),
        bytes([0xA0, 0x01, 0x03, 0]),
        PING_V7,
    ]


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        ((), {}),
        ((256,), {}),
        ((-1,), {}),
        ((3,), {"brightness": 101}),
        ((3,), {"brightness": -1}),
        ((3,), {"kelvin": 2699}),
        ((0,), {"brightness": 50}),
        ((0,), {"kelvin": 3000}),
    ],
)
async def test_activate_invalid_does_not_connect(lamp, args, kwargs):
    with pytest.raises(ValueError):
        await lamp.activate(*args, **kwargs)
    lamp.establish_mock.assert_not_awaited()


async def test_activate_corrects_a_wrong_scene_once(lamp, fake, monkeypatch):
    """The lamp sometimes ends in its default scene instead."""
    execute = fake._execute
    selections = 0

    def fall_back_once(data):
        nonlocal selections
        execute(data)
        if data[1:3] == b"\x02\x05":
            selections += 1
            if selections == 1:
                fake.current_scene = 1

    monkeypatch.setattr(fake, "_execute", fall_back_once)
    state = await lamp.activate(7, brightness=20)
    sequence = [bytes([0xA0, 0x02, 0x05, 7]), bytes([0xA0, 0x01, 0x03, 20]), PING_V7]
    assert fake.written() == sequence * 2
    assert state.current_scene_id == 7


@pytest.mark.parametrize(
    ("request_", "raw_status", "message"),
    [
        ({"scene_id": 7}, None, "scene 1 instead of 7"),
        ({"brightness": 20}, status_bytes(3000, 21, 1), "brightness 21 instead of 20"),
        ({"kelvin": 2700}, status_bytes(3000, 20, 1), "kelvin 3000 instead of 2700"),
    ],
)
async def test_activate_fails_after_second_wrong_state(
    lamp, fake, monkeypatch, request_, raw_status, message
):
    fake.current_scene = 1
    fake.raw_status = raw_status
    monkeypatch.setattr(fake, "_execute", lambda data: None)
    with pytest.raises(LukeRobertsError, match=message):
        await lamp.activate(**request_)
    assert fake.written().count(PING_V7) == 2
    assert lamp.current_scene_id == 1  # what the lamp really reports


async def test_activate_skips_values_the_lamp_does_not_report(lamp, fake):
    fake.raw_status = b"\xff" * 8
    state = await lamp.activate(7, brightness=20, kelvin=3000)
    assert (state.brightness, state.kelvin) == (None, None)
    assert fake.written().count(PING_V7) == 1


async def test_set_brightness_while_off_reports_the_default_scene(
    lamp, fake, monkeypatch
):
    await lamp.switch_off()
    execute = fake._execute

    def come_on(data):
        execute(data)
        fake.current_scene = 4

    monkeypatch.setattr(fake, "_execute", come_on)
    await lamp.set_brightness(20)
    assert lamp.is_on
    assert lamp.state.current_scene_id == 4
    assert lamp.state.brightness == 20


async def test_reselecting_the_scene_updates_the_status(lamp, fake):
    await lamp.activate(3, brightness=20)
    fake.brightness = 80  # the scene's own value is back
    await lamp.select_scene(3)
    assert lamp.state.brightness == 80


async def test_immediate_light_waits_after_off(lamp, fake, monkeypatch):
    assert module.OFF_SETTLE_TIME == 0.5
    monkeypatch.setattr(module, "OFF_SETTLE_TIME", 0.1)
    await lamp.switch_off()
    await lamp.set_downlight(3000, 50)
    times = {entry[:14]: when for when, entry in fake.log}
    assert times["write a0010202"] - times["write a0020500"] >= 0.1
    assert lamp.current_scene_id == 0
    assert lamp.is_on  # read back: a part is lit


async def test_immediate_light_does_not_wait_otherwise(lamp, fake, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(module, "OFF_SETTLE_TIME", 0.05)
    await lamp.switch_off()
    await asyncio.sleep(0.06)
    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    await lamp.set_downlight(3000, 50)
    await lamp.set_downlight(3000, 60)
    sleep.assert_not_awaited()


async def test_immediate_light_reads_the_state_back(lamp, fake):
    await lamp.select_scene(3)
    fake.kelvin = 3500
    await lamp.set_downlight(3500, 50)
    assert lamp.state.kelvin == 3500


# --- ping ------------------------------------------------------------------------


async def test_ping_returns_api_version(lamp, fake):
    fake.responses[bytes([0xA0, 0x02, 0x00])] = b"\x00\x02"
    assert await lamp.ping() == 2


async def test_ping_falls_back_to_v1(lamp, fake):
    fake.responses[bytes([0xA0, 0x02, 0x00])] = b"\x87"
    assert await lamp.ping() == 1
    assert fake.written()[-1] == bytes([0xA0, 0x01, 0x00])


async def test_ping_detects_security_code(lamp, fake):
    fake.responses[bytes([0xA0, 0x02, 0x00])] = b"\xfc"
    with pytest.raises(LukeRobertsForbiddenError):
        await lamp.ping()


async def test_ping_without_answer_is_connection_error(lamp, fake):
    fake.responder = lambda data: None
    with (
        patch.object(module, "RESPONSE_TIMEOUT", 0.01),
        pytest.raises(LukeRobertsConnectionError),
    ):
        await lamp.ping()


# --- scene enumeration --------------------------------------------------------


async def test_update_scenes(lamp, fake, client):
    # Query Scene response: 00 01 NN <utf-8 name>
    scene_chain(
        fake,
        {0: (3, b"Off"), 3: (7, b"Lesen"), 7: (0xFF, b"Entspannen\x00")},
    )
    await lamp.update_scenes()
    assert lamp.scenes == [
        Scene(id=0, name="Off"),
        Scene(id=3, name="Lesen"),
        Scene(id=7, name="Entspannen"),  # trailing NUL stripped
    ]
    assert fake.written() == [
        bytes([0xA0, 0x01, 0x01, 0x00]),
        bytes([0xA0, 0x01, 0x01, 0x03]),
        bytes([0xA0, 0x01, 0x01, 0x07]),
    ]
    client.disconnect.assert_not_awaited()


async def test_update_scenes_twice_does_not_duplicate(lamp, fake):
    scene_chain(fake, {0: (0xFF, b"Off")})
    await lamp.update_scenes()
    await lamp.update_scenes()
    assert lamp.scenes == [Scene(id=0, name="Off")]


async def test_update_scenes_error_status_raises(lamp, fake):
    fake.responses[bytes([0xA0, 0x01, 0x01, 0x00])] = b"\xfc"
    with pytest.raises(LukeRobertsForbiddenError, match="0xfc"):
        await lamp.update_scenes()
    assert lamp.scenes == []


async def test_update_scenes_drops_cut_off_multibyte_char(lamp, fake):
    scene_chain(fake, {0: (0xFF, b"Caf\xc3")})  # truncated multibyte char
    await lamp.update_scenes()
    assert lamp.scenes[0].name == "Caf"


async def test_update_scenes_invalid_utf8_is_replaced(lamp, fake):
    scene_chain(fake, {0: (0xFF, b"Ca\xfff")})
    await lamp.update_scenes()
    assert lamp.scenes[0].name == "Ca�f"


async def test_late_status_is_not_taken_as_scene_response(lamp, fake, monkeypatch):
    monkeypatch.setattr(module, "COMMAND_RESPONSE_TIMEOUT", 0.05)
    fake.latency = 0.08  # the status arrives after the command gave up waiting
    await lamp.set_brightness(10)
    scene_chain(fake, {0: (0xFF, b"Off")})
    fake.latency = 0.2  # the stale status arrives before the real scene answer
    await lamp.update_scenes()
    assert lamp.scenes == [Scene(id=0, name="Off")]


async def test_update_scenes_detects_loop(lamp, fake):
    scene_chain(fake, {0: (3, b"Off"), 3: (0, b"Loop")})
    with pytest.raises(LukeRobertsError, match="loop"):
        await lamp.update_scenes()


# --- update() ----------------------------------------------------------------


async def test_update_reads_scene_list_once(lamp, fake):
    scene_chain(fake, {0: (2, b"Off"), 2: (0xFF, b"Hell")})
    fake.current_scene = 2
    state = await lamp.update()
    assert state.is_on
    assert state.current_scene_name == "Hell"
    assert state.scenes == (Scene(0, "Off"), Scene(2, "Hell"))
    queries = len(fake.written())
    await lamp.update()
    assert fake.written()[queries:] == [PING_V7]  # scene list not re-read
    await lamp.update(refresh_scenes=True)
    assert len(fake.written()) == 2 * queries + 1


async def test_update_reads_status(lamp, fake, client):
    scene_chain(fake, {0: (2, b"Off"), 2: (0xFF, b"Hell")})
    fake.current_scene = 2
    # 3300 K = 0C E4, little endian in the status
    fake.raw_status = bytes.fromhex("88f41871e40c2a01")
    state = await lamp.update()
    assert (state.is_on, state.brightness, state.kelvin) == (True, 42, 3300)
    assert fake.written()[-1] == PING_V7
    client.read_gatt_char.assert_awaited_once_with(CURRENTSCENE_UUID)


async def test_update_reports_on_when_only_a_part_is_lit(lamp, fake):
    scene_chain(fake, {0: (0xFF, b"Off")})
    fake.part_lit = True
    state = await lamp.update()
    assert state.current_scene_id == 0
    assert state.is_on
    assert lamp.is_on


@pytest.mark.parametrize(
    "raw",
    [
        bytes.fromhex("ffffffff00ffffff"),  # seen on a real lamp
        status_bytes(3000, 101, 1),
        status_bytes(3000, 50, 2),
        status_bytes(3000, 50, 1)[:7],
    ],
)
async def test_implausible_status_is_unknown_not_an_error(lamp, fake, raw):
    scene_chain(fake, {0: (0xFF, b"Off")})
    fake.current_scene = 3
    fake.raw_status = raw
    state = await lamp.update()
    assert state.brightness is None
    assert state.kelvin is None
    assert state.is_on  # from the scene id
    fake.current_scene = 0
    assert not (await lamp.update()).is_on


async def test_status_fallback_without_ping_v7(lamp, fake, client):
    scene_chain(fake, {0: (0xFF, b"Off")})
    fake.current_scene = 2
    fake.responses[PING_V7] = b"\x87"
    fake.responses[bytes([0xA0, 0x02, 0x00])] = b"\x00\x06"
    state = await lamp.update()
    assert (state.is_on, state.brightness, state.kelvin) == (True, 60, 3000)
    client.read_gatt_char.assert_awaited_with(STATUS_UUID)
    await lamp.update()
    # V7 is tried once per instance
    assert fake.written()[1:] == [PING_V7, *[bytes([0xA0, 0x02, 0x00])] * 2]


async def test_status_fallback_without_characteristic(lamp, fake, client):
    scene_chain(fake, {0: (0xFF, b"Off")})
    fake.current_scene = 2
    fake.responses[PING_V7] = b"\x87"
    client.services.get_characteristic.side_effect = lambda uuid: None
    state = await lamp.update()
    assert (state.is_on, state.brightness, state.kelvin) == (True, None, None)


@pytest.mark.parametrize("v7_answer", [b"\xfc", b"\x87"])
async def test_every_update_detects_security_code(lamp, fake, v7_answer):
    scene_chain(fake, {0: (0xFF, b"Off")})
    await lamp.update()
    fake.responses[PING_V7] = v7_answer
    fake.responses[bytes([0xA0, 0x02, 0x00])] = b"\xfc"
    with pytest.raises(LukeRobertsForbiddenError):
        await lamp.update()


async def test_scene_change_forgets_the_old_status(lamp, fake):
    scene_chain(fake, {0: (0xFF, b"Off")})
    fake.current_scene = 2
    assert (await lamp.update()).brightness == 60
    fake.current_scene = 0
    await lamp.update_current_scene()
    assert lamp.state.brightness is None
    assert not lamp.is_on


async def test_update_disconnect_after(lamp, fake, client):
    scene_chain(fake, {0: (0xFF, b"Off")})
    await lamp.update(disconnect_after=True)
    await asyncio.sleep(0.01)
    client.disconnect.assert_awaited_once()


async def test_update_current_scene(lamp, fake):
    fake.current_scene = 0
    await lamp.update_current_scene()
    assert not lamp.is_on
    fake.current_scene = 7
    await lamp.update_current_scene()
    assert lamp.is_on
    assert lamp.current_scene_id == 7


async def test_update_current_scene_failure(lamp, client):
    client.read_gatt_char.side_effect = BleakError("boom")
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.update_current_scene()
    client.disconnect.assert_awaited_once()


async def test_hung_read_times_out_and_releases_lock(lamp, fake, client, monkeypatch):
    monkeypatch.setattr(module, "GATT_TIMEOUT", 0.05)

    async def hang(uuid):
        await asyncio.sleep(3600)

    client.read_gatt_char.side_effect = hang
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.update_current_scene()
    client.read_gatt_char.side_effect = fake._read
    await lamp.set_brightness(10)  # the lock was released
    assert fake.written()[-2] == bytes([0xA0, 0x01, 0x03, 10])


# --- device information ---------------------------------------------------------


async def test_read_device_info_all_fields(lamp, fake):
    fake.device_info = {
        MANUFACTURER_NAME_UUID: b"Luke Roberts",
        MODEL_NUMBER_UUID: b"Model F",
        SERIAL_NUMBER_UUID: b"12345",
        HARDWARE_REVISION_UUID: b"2.0",
        FIRMWARE_REVISION_UUID: b"1.2.3",
        SOFTWARE_REVISION_UUID: b"4.5",
    }
    assert lamp.device_info is None
    info = await lamp.read_device_info()
    assert info == LampInfo(
        manufacturer="Luke Roberts",
        model="Model F",
        serial_number="12345",
        hardware_version="2.0",
        firmware_version="1.2.3",
        software_version="4.5",
    )
    assert lamp.device_info is info


async def test_read_device_info_only_firmware(lamp, fake, client):
    fake.device_info = {FIRMWARE_REVISION_UUID: b"1.1.1"}
    info = await lamp.read_device_info()
    assert info == LampInfo(firmware_version="1.1.1")
    assert info.manufacturer is None
    assert info.model is None
    client.read_gatt_char.assert_awaited_once_with(FIRMWARE_REVISION_UUID)


async def test_read_device_info_strips_nul_and_whitespace(lamp, fake):
    fake.device_info = {
        FIRMWARE_REVISION_UUID: b" 1.2.3\r\n\x00\x00",
        MODEL_NUMBER_UUID: b"\x00\x00",
    }
    info = await lamp.read_device_info()
    assert info.firmware_version == "1.2.3"
    assert info.model is None


async def test_read_device_info_failure(lamp, fake, client):
    fake.device_info = {FIRMWARE_REVISION_UUID: b"1.2.3"}
    client.read_gatt_char.side_effect = BleakError("boom")
    with pytest.raises(LukeRobertsConnectionError):
        await lamp.read_device_info()
    client.disconnect.assert_awaited_once()
    assert lamp.device_info is None


def test_get_current_scene_compat(device):
    lamp = LuvoLamp(device)
    lamp._scenes = [Scene(id=5, name="Reading")]
    lamp._current_scene = 5
    with pytest.warns(DeprecationWarning):
        assert lamp.get_current_scene(True) == 5
    with pytest.warns(DeprecationWarning):
        assert lamp.get_current_scene() == "Reading"
    lamp._current_scene = 9
    assert lamp.current_scene_name is None
    with pytest.raises(ValueError), pytest.warns(DeprecationWarning):
        lamp.get_current_scene()


# --- discovery ----------------------------------------------------------------


async def test_find_lamp_returns_none_when_not_found():
    with patch(
        "pylukeroberts.pylukeroberts.BleakScanner.find_device_by_filter",
        new=AsyncMock(return_value=None),
    ) as finder:
        assert await find_lamp(timeout=5.0) is None
    assert finder.call_args.kwargs["timeout"] == 5.0


async def test_discover_lamps_returns_only_luke_roberts_lamps():
    lamp_device = MagicMock()
    lamp_adv = MagicMock()
    lamp_adv.service_uuids = [SERVICE_UUID]
    other_device = MagicMock()
    other_adv = MagicMock()
    other_adv.service_uuids = ["0000180f-0000-1000-8000-00805f9b34fb"]
    found = {
        "AA:BB:CC:DD:EE:FF": (lamp_device, lamp_adv),
        "11:22:33:44:55:66": (other_device, other_adv),
    }
    with patch(
        "pylukeroberts.pylukeroberts.BleakScanner.discover",
        new=AsyncMock(return_value=found),
    ) as discover:
        assert await discover_lamps(timeout=3.0) == [lamp_device]
    assert discover.call_args.kwargs["timeout"] == 3.0
