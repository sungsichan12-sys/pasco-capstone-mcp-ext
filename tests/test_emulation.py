# Copyright 2026 Capstone MCP contributors.
"""Virtual PASCO hardware: protocol, models, profiles and the loopback server."""

from __future__ import annotations

import asyncio
import math
import socket
import struct
from typing import TYPE_CHECKING

import pytest

from capstone_mcp.emulation import (
    ModelSpec,
    VirtualDeviceController,
    VirtualDeviceOperation,
    VirtualDeviceRequest,
    protocol,
)
from capstone_mcp.emulation.profiles import (
    PASPORT_SENSORS,
    ChannelState,
    Datasheets,
    DeviceProfile,
    ProfileError,
    available_profiles,
    load_datasheets,
)
from capstone_mcp.emulation.server import Configuration, VirtualHardwareServer
from capstone_mcp.emulation.signals import ExpressionError, NoiseLevel, SignalModel
from capstone_mcp.instruments import InstrumentAction, InstrumentRequest

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

# A WRITE frame captured from Capstone 2.13.4 (READ_NVR on the interface service).
CAPTURED_WRITE = bytes.fromhex(
    "00000040000900000024"
    "0056006f006c00740061006700650020003100320033002d003400350037003e00370030"
    "4a00000200000003251f010000000300",
)

DATASHEET = """<?xml version="1.0"?>
<Datasheets>
  <Sensors>
    <Sensor ID="2031" Tag="WirelessVoltageSensor" Model="PS-3211" Model="dup">
      <Measurement ID="0" NameTag="RawVoltage" Type="RawDigital" DataSize="2" Internal="1"/>
      <Measurement ID="1" NameTag="CalVoltage" Type="FactoryCal" Inputs="0" Params="32768,0,65536,5"/>
      <Measurement ID="2" NameTag="CalVoltage" Type="FactoryCal" Inputs="0" Params="32768,0,65536,15"/>
      <Measurement ID="3" NameTag="Voltage" UnitType="V" Type="Select" Inputs="1,2" Visible="1"/>
    </Sensor>
    <Sensor ID="2047" Tag="WirelessRotaryMotionSensor" Model="PS-3220">
      <Measurement ID="0" NameTag="RawCountChange" Type="RawDigital" DataSize="2" TwosComp="1"/>
      <Measurement ID="1" NameTag="Angle" UnitType="rad" Type="RotaryPos" Inputs="0" Params="6.28319,2000" Visible="1"/>
      <Measurement ID="2" NameTag="AngularVelocity" UnitType="radps" Type="Derivative" Inputs="1" Visible="1"/>
    </Sensor>
  </Sensors>
  <Interfaces>
    <Interface ID="1031" NameTag="WirelessVoltage" AdvertisingName="Voltage">
      <Channel ID="0" SensorID="2031" Type="Pasport"/>
    </Interface>
    <Interface ID="1041" NameTag="WirelessRotaryMotion" AdvertisingName="Rotary Motion">
      <Channel ID="0" SensorID="2047" Type="Pasport"/>
    </Interface>
  </Interfaces>
</Datasheets>
"""


@pytest.fixture
def sheets(tmp_path: Path) -> Datasheets:
    path = tmp_path / "datasheets.xml"
    path.write_text(DATASHEET, encoding="utf-8")
    return load_datasheets(path)


# --- protocol ---------------------------------------------------------------


def test_advertised_name_encodes_interface() -> None:
    assert protocol.advertised_name("Voltage", "123-457", 1031) == "Voltage 123-457>70"
    assert protocol.encode_interface_char(1024) == "0"
    assert protocol.encode_interface_char(1024 + 26) == "A"
    with pytest.raises(ValueError, match="cannot be advertised"):
        protocol.encode_interface_char(17)


def test_decodes_captured_write_frame() -> None:
    request = protocol.decode_request(CAPTURED_WRITE)
    assert request.command == protocol.Command.WRITE
    assert request.address == "Voltage 123-457>70"
    assert request.characteristic == 0x4A000002
    assert request.data == bytes.fromhex("251f01")


def test_frame_buffer_splits_stream() -> None:
    first = protocol.result(ok=True)
    second = protocol.advertisement("AirLink 123-456>00", 1024)
    buffer = protocol.FrameBuffer()
    joined = first + second
    assert buffer.feed(joined[:5]) == []
    assert buffer.feed(joined[5:]) == [first, second]


def test_notification_layout() -> None:
    frame = protocol.notification("X", 0x4A000104, b"\x01\x02")
    reader = protocol.Reader(frame)
    reader.int32()
    assert reader.int16() == protocol.Event.NOTIFICATION
    assert reader.qstring() == "X"
    assert reader.int32() & 0xFFFFFFFF == 0x4A000104
    assert reader.qbytes() == b"\x01\x02"
    assert reader.int32() == 2


# --- signal models ----------------------------------------------------------


def test_model_evaluates_whitelisted_math() -> None:
    model = SignalModel(
        "A*exp(-b*t)*cos(2*pi*f*t)",
        {"A": 2.0, "b": 0.5, "f": 1.0},
        noise=NoiseLevel.NONE,
    )
    assert model.ideal(0.0) == pytest.approx(2.0)
    assert model.ideal(1.0) == pytest.approx(2.0 * math.exp(-0.5))


@pytest.mark.parametrize(
    "expression",
    [
        "__import__('os')",
        "t.real",
        "open('x')",
        "[t]",
        "lambda: t",
        "x + 1",
        "sin(t=1)",
    ],
)
def test_model_rejects_unsafe_or_unknown_syntax(expression: str) -> None:
    with pytest.raises(ExpressionError):
        SignalModel(expression)


def test_noise_levels_scale_with_span_and_are_seeded() -> None:
    quiet = SignalModel("sin(t)", noise=NoiseLevel.NONE)
    loud = SignalModel("sin(t)", noise=NoiseLevel.HIGH, seed=7)
    again = SignalModel("sin(t)", noise=NoiseLevel.HIGH, seed=7)
    assert quiet.sigma == 0
    assert loud.sigma == pytest.approx(0.06 * loud.span())
    assert [loud.sample(0.1 * k) for k in range(5)] == [
        again.sample(0.1 * k) for k in range(5)
    ]
    assert SignalModel("1", noise_sigma=0.25).sigma == 0.25


def test_model_reports_non_finite_values() -> None:
    with pytest.raises(ExpressionError, match="cannot be evaluated"):
        SignalModel("log(t - 100)")


def test_reserved_parameter_names_are_rejected() -> None:
    with pytest.raises(ExpressionError, match="reserved"):
        SignalModel("t", {"pi": 3.0})


# --- profiles -----------------------------------------------------------------


def test_voltage_profile_inverts_factory_calibration_per_range(sheets: Datasheets) -> None:
    profile = available_profiles(sheets)["ps-3211"]
    assert profile.advertising_name == "Voltage"
    assert profile.measurement_names() == ["Voltage (V)"]
    low = ChannelState(range_code=1)
    high = ChannelState(range_code=2)
    assert (
        struct.unpack("<H", profile.encode({"Voltage": 2.5}, low))[0] == 32768 + 16384
    )
    assert (
        struct.unpack("<H", profile.encode({"Voltage": 7.5}, high))[0] == 32768 + 16384
    )
    assert struct.unpack("<H", profile.encode({"Voltage": 99.0}, high))[0] == 65535


def test_rotary_profile_sends_count_changes(sheets: Datasheets) -> None:
    profile = available_profiles(sheets)["ps-3220"]
    assert profile.measurement_names() == ["Angle (rad)"]
    state = ChannelState()
    deltas = [
        struct.unpack("<h", profile.encode({"Angle": a}, state))[0]
        for a in (0.0, math.pi, math.pi / 2)
    ]
    assert deltas == [0, 1000, -500]
    state.reset()
    assert struct.unpack("<h", profile.encode({"Angle": math.pi}, state))[0] == 1000


def test_derivative_measurements_are_not_offered(sheets: Datasheets) -> None:
    profile = available_profiles(sheets)["ps-3220"]
    with pytest.raises(ProfileError, match="cannot drive"):
        profile.resolve("AngularVelocity")


def test_wired_rotary_motion_through_airlink() -> None:
    sensor = PASPORT_SENSORS["PS-2120"]
    profile = DeviceProfile(
        key="airlink-ps-2120",
        title="t",
        advertising_name="AirLink",
        interface_id=1024,
        wired=True,
        pasport=sensor,
    )
    state = ChannelState(sample_size=4)
    assert profile.sensor_id == 0x046B
    first = profile.encode({"Angle": 2 * math.pi}, state)
    assert int.from_bytes(first, "little", signed=True) == 4000


def test_datasheet_duplicate_attributes_are_tolerated(sheets: Datasheets) -> None:
    assert sheets.sensors[2031].model == "PS-3211"


# --- loopback server ----------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write(address: str, char: int, data: bytes) -> bytes:
    body = (
        protocol.qstring(address)
        + struct.pack(">I", char)
        + protocol.qbytes(data)
        + struct.pack(">i", len(data))
        + b"\x00"
    )
    return protocol.frame(protocol.Command.WRITE, body)


async def _read_events(
    reader: asyncio.StreamReader,
    buffer: protocol.FrameBuffer,
    want: Callable[[int, protocol.Reader], bool],
    limit_s: float = 3.0,
) -> list[protocol.Reader]:
    found: list[protocol.Reader] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit_s
    while loop.time() < deadline:
        chunk = await asyncio.wait_for(reader.read(65536), deadline - loop.time())
        for packet in buffer.feed(chunk):
            r = protocol.Reader(packet)
            r.int32()
            event = r.int16()
            if want(event, r):
                found.append(r)
                return found
    msg = "Expected event not received."
    raise AssertionError(msg)


def test_server_advertises_connects_and_streams(sheets: Datasheets) -> None:
    server_port, capstone_port = _free_port(), _free_port()
    server = VirtualHardwareServer(server_port=server_port, capstone_port=capstone_port)
    profile = available_profiles(sheets)["ps-3211"]
    model = SignalModel("1.5", noise=NoiseLevel.NONE)
    config = Configuration(profile=profile, models={"Voltage": model}, serial="111-222")
    server.configure(config)

    async def capstone() -> list[int]:
        accepted: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
            asyncio.Queue()
        )

        async def on_dial(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            await accepted.put((r, w))

        listener = await asyncio.start_server(on_dial, "127.0.0.1", capstone_port)
        events_reader, events_writer = await asyncio.open_connection(
            "127.0.0.1", server_port,
        )
        _, commands = await accepted.get()
        buffer = protocol.FrameBuffer()
        name = config.name
        commands.write(protocol.frame(protocol.Command.START_SCAN, b""))
        await _read_events(
            events_reader,
            buffer,
            lambda e, r: (
                e == protocol.Event.ADVERTISEMENT
                and r.int32() == 1031
                and (r.int32(), r.int32(), r.data[r.position :]) is not None
            ),
        )
        commands.write(protocol.frame(protocol.Command.CONNECT, protocol.qstring(name)))
        commands.write(_write(name, 0x4A000102, bytes.fromhex("0110270000020000")))
        commands.write(_write(name, 0x4A000102, bytes.fromhex("28000002")))
        commands.write(_write(name, 0x4A000002, bytes.fromhex("06feff")))
        samples: list[int] = []

        def is_data(event: int, r: protocol.Reader) -> bool:
            if event != protocol.Event.NOTIFICATION:
                return False
            r.qstring()
            if r.int32() & 0xFFFFFFFF != 0x4A000104:
                return False
            payload = r.qbytes()
            samples.append(struct.unpack_from("<H", payload, 1)[0])
            return len(samples) >= 3

        await _read_events(events_reader, buffer, is_data)
        commands.write(_write(name, 0x4A000002, bytes.fromhex("07")))
        await commands.drain()
        events_writer.close()
        commands.close()
        listener.close()
        return samples

    server.start()
    try:
        samples = asyncio.run(capstone())
    finally:
        server.stop()
    expected = round(32768 + 1.5 / 15 * 32768)
    assert samples[:3] == [expected] * 3
    assert server.stats.samples_sent >= 3


def test_second_server_reports_busy_port() -> None:
    port = _free_port()
    first = VirtualHardwareServer(server_port=port, capstone_port=_free_port())
    second = VirtualHardwareServer(server_port=port, capstone_port=_free_port())
    first.start()
    try:
        with pytest.raises(RuntimeError, match="in use"):
            second.start()
        assert not second.running
    finally:
        first.stop()


# --- controller and instrument routing ---------------------------------------------


def test_controller_lifecycle(sheets: Datasheets, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "capstone_mcp.emulation.available_profiles",
        lambda: available_profiles(sheets),
    )
    monkeypatch.setattr(
        "capstone_mcp.emulation.find_profile",
        lambda key: __import__(
            "capstone_mcp.emulation.profiles",
            fromlist=["find_profile"],
        ).find_profile(key, sheets),
    )
    controller = VirtualDeviceController(
        VirtualHardwareServer(server_port=_free_port(), capstone_port=_free_port()),
    )
    listed = controller.handle(
        VirtualDeviceRequest(operation=VirtualDeviceOperation.PROFILES),
    )
    assert {p.key for p in listed.profiles or []} >= {"ps-3211", "airlink-ps-2120"}
    started = controller.handle(
        VirtualDeviceRequest(
            operation=VirtualDeviceOperation.START,
            profile="PS-3211",
            models=[
                ModelSpec(expression="A*sin(t)", parameters={"A": 1.0}, noise="medium"),
            ],
        ),
    )
    try:
        assert started.status.listening
        assert started.status.advertised_name == "Voltage 123-456>70"
        assert started.next_steps
        with pytest.raises(ValueError, match="cannot change the sensor profile"):
            controller.handle(
                VirtualDeviceRequest(
                    operation=VirtualDeviceOperation.UPDATE,
                    profile="PS-3220",
                    models=[ModelSpec(expression="t")],
                ),
            )
        updated = controller.handle(
            VirtualDeviceRequest(
                operation=VirtualDeviceOperation.UPDATE,
                profile="PS-3211",
                models=[ModelSpec(expression="2", noise="none")],
            ),
        )
        assert updated.status.measurements["Voltage"].startswith("2 ")
    finally:
        stopped = controller.handle(
            VirtualDeviceRequest(operation=VirtualDeviceOperation.STOP),
        )
    assert not stopped.status.listening


def test_controller_validates_requests() -> None:
    controller = VirtualDeviceController(
        VirtualHardwareServer(server_port=_free_port(), capstone_port=_free_port()),
    )
    with pytest.raises(ValueError, match="profile is required"):
        controller.handle(VirtualDeviceRequest(operation=VirtualDeviceOperation.START))
    with pytest.raises(ValueError, match="No virtual device"):
        controller.handle(
            VirtualDeviceRequest(
                operation=VirtualDeviceOperation.UPDATE,
                profile="PS-2120",
                models=[ModelSpec(expression="t")],
            ),
        )


def test_instrument_request_accepts_virtual_device() -> None:
    request = InstrumentRequest.model_validate(
        {
            "action": "virtual_device",
            "virtual_device": {"operation": "status"},
        },
    )
    assert request.action == InstrumentAction.VIRTUAL_DEVICE
    assert request.virtual_device is not None
