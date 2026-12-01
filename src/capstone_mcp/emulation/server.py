# Copyright 2026 Capstone MCP contributors.
"""Local stand-in for Capstone's BLE server that serves one virtual device.

Start it before Capstone. Capstone then finds the device under Hardware Setup
like real PASCO hardware, and recordings receive samples generated from the
configured :class:`~capstone_mcp.emulation.signals.SignalModel`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from capstone_mcp.emulation import protocol
from capstone_mcp.emulation.profiles import ChannelState, ProfileError
from capstone_mcp.emulation.protocol import Command

if TYPE_CHECKING:
    from capstone_mcp.emulation.profiles import DeviceProfile
    from capstone_mcp.emulation.signals import SignalModel

LOGGER: Final = logging.getLogger(__name__)
ADVERTISE_INTERVAL_S: Final = 1.0
STREAM_TICK_S: Final = 0.02
DEFAULT_PERIOD_US: Final = 50_000
MAX_SAMPLES_PER_TICK: Final = 400
START_TIMEOUT_S: Final = 5.0

# Replies to generic PASCO commands, after the ``C0 00 <cmd>`` header.
_GENERIC_REPLIES: Final[dict[int, bytes]] = {
    0x27: bytes([1, 0x39, 0x30, 0x00, 20, 20, 0x18, 0x00, 0x00, 0x10]),
    0x15: bytes([2, 10]),
    0x04: b"",
    0x18: bytes([0x10, 0x0F, 95, 0, 0x04]),
    0x22: bytes(8),
    0x13: bytes([1]),
}
CMD_SET_PERIOD: Final = 0x01
CMD_START: Final = 0x06
CMD_STOP: Final = 0x07
CMD_SENSOR_ID: Final = 0x08
CMD_SPI: Final = 0x0F
CMD_READ_NVR: Final = 0x25
CMD_SET_RANGE: Final = 0x28


class PortBusyError(RuntimeError):
    """Raised when Capstone's own BLE server already owns the port."""


@dataclass
class Configuration:
    """The device currently offered to Capstone."""

    profile: DeviceProfile
    models: dict[str, SignalModel]
    serial: str = "123-456"

    @property
    def name(self) -> str:
        """Advertised BLE name."""
        return protocol.advertised_name(
            self.profile.advertising_name,
            self.serial,
            self.profile.interface_id,
        )


@dataclass
class Statistics:
    """Observable state for status reports."""

    capstone_connected: bool = False
    device_connected: bool = False
    streaming: bool = False
    samples_sent: int = 0
    runs_started: int = 0
    sample_period_s: float | None = None
    last_error: str | None = None
    started_at: float = field(default_factory=time.time)


class _Session:
    """One Capstone connection."""

    def __init__(
        self, server: VirtualHardwareServer, out: asyncio.StreamWriter,
    ) -> None:
        self.server = server
        self.out = out
        self.scanning = False
        self.channels: dict[int, ChannelState] = {}
        self.periods: dict[int, int] = {}
        self.stream_task: asyncio.Task[None] | None = None
        self.tasks: set[asyncio.Task[None]] = set()

    def send(self, data: bytes) -> None:
        if not self.out.is_closing():
            self.out.write(data)

    def spawn(self, coroutine: object) -> None:
        task = asyncio.ensure_future(coroutine)  # type: ignore[arg-type]
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def channel(self, service: int) -> ChannelState:
        return self.channels.setdefault(service, ChannelState())

    async def advertise(self) -> None:
        while True:
            config = self.server.configuration
            if self.scanning and config is not None:
                self.send(
                    protocol.advertisement(config.name, config.profile.interface_id),
                )
            await asyncio.sleep(ADVERTISE_INTERVAL_S)

    async def handle(self, packet: bytes) -> None:
        request = protocol.decode_request(packet)
        config = self.server.configuration
        ours = config is not None and request.address == config.name
        ok = True
        if request.command == Command.START_SCAN:
            self.scanning = True
        elif request.command == Command.STOP_SCAN:
            self.scanning = False
        elif request.command == Command.CONNECT:
            ok = ours
            self.server.stats.device_connected = ok
        elif request.command == Command.DISCONNECT:
            self.stop_stream()
            self.server.stats.device_connected = False
        elif request.command == Command.ENABLE_NOTIFY:
            ok = ours
        self.send(protocol.result(ok))
        if request.command == Command.START_SCAN and config is not None:
            self.send(protocol.advertisement(config.name, config.profile.interface_id))
        if (
            request.command == Command.WRITE
            and ours
            and request.characteristic is not None
        ):
            self.send(protocol.write_complete(request.address or ""))
            self.on_write(request.address or "", request.characteristic, request.data)

    def reply(
        self, address: str, service: int, command: int, data: bytes = b"",
    ) -> None:
        char = protocol.characteristic(service, protocol.CHAR_RESPONSE)
        payload = bytes([protocol.RESPONSE_HEADER, 0, command]) + data
        self.send(protocol.notification(address, char, payload))

    def on_write(self, address: str, char: int, payload: bytes) -> None:
        if (char & 0xFF) != protocol.CHAR_COMMAND or not payload:
            return
        service = (char >> 8) & 0xFF
        command = payload[0]
        config = self.server.configuration
        if command == CMD_SET_PERIOD and len(payload) >= 6:  # noqa: PLR2004
            self.periods[service] = struct.unpack_from("<I", payload, 1)[0]
            self.channel(service).sample_size = payload[5]
        elif command == CMD_SET_RANGE and len(payload) >= 4:  # noqa: PLR2004
            self.channel(service).range_code = payload[3]
        elif command == CMD_START:
            mask = struct.unpack_from("<H", payload, 1)[0] if len(payload) >= 3 else 0x2  # noqa: PLR2004
            self.start_stream(address, mask)
        elif command == CMD_STOP:
            self.stop_stream()
        elif command == CMD_SENSOR_ID and config is not None:
            sensor = struct.pack("<H", config.profile.sensor_id)
            self.reply(address, service, command, sensor)
            char = protocol.characteristic(service, protocol.CHAR_RESPONSE)
            event = bytes([protocol.SENSOR_ID_EVENT]) + sensor
            self.send(protocol.notification(address, char, event))
            return
        if command == CMD_SPI:
            data = bytes(payload[1] if len(payload) > 1 else 0)
        elif command == CMD_READ_NVR:
            data = bytes(payload[2] if len(payload) > 2 else 1)  # noqa: PLR2004
        else:
            data = _GENERIC_REPLIES.get(command, b"")
        self.reply(address, service, command, data)

    def start_stream(self, address: str, mask: int) -> None:
        self.stop_stream()
        services = [s for s in range(1, 16) if mask & (1 << s)] or [1]
        service = services[0]
        self.stream_task = asyncio.ensure_future(self.stream(address, service))

    def stop_stream(self) -> None:
        if self.stream_task is not None:
            self.stream_task.cancel()
            self.stream_task = None
        self.server.stats.streaming = False

    async def stream(self, address: str, service: int) -> None:
        stats = self.server.stats
        state = self.channel(service)
        state.reset()
        period = (self.periods.get(service) or DEFAULT_PERIOD_US) / 1e6
        stats.sample_period_s = period
        stats.streaming = True
        stats.runs_started += 1
        char = protocol.characteristic(service, protocol.CHAR_DATA)
        start = asyncio.get_running_loop().time()
        index = 0
        sequence = 0
        try:
            while True:
                config = self.server.configuration
                elapsed = asyncio.get_running_loop().time() - start
                due = min(int(elapsed / period) + 1, index + MAX_SAMPLES_PER_TICK)
                while config is not None and index < due:
                    t = index * period
                    values = {
                        name: model.sample(t) for name, model in config.models.items()
                    }
                    sample = config.profile.encode(values, state)
                    packet = bytes([sequence]) + sample
                    self.send(protocol.notification(address, char, packet))
                    sequence = (sequence + 1) & 0x1F
                    index += 1
                    stats.samples_sent += 1
                await asyncio.sleep(STREAM_TICK_S)
        except asyncio.CancelledError:
            raise
        except (ProfileError, ValueError, ArithmeticError) as error:
            stats.last_error = f"Sample generation stopped: {error}"
            LOGGER.warning(stats.last_error)
        finally:
            stats.streaming = False


class VirtualHardwareServer:
    """Thread-hosted asyncio server that impersonates Capstone's BLE service."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        server_port: int = protocol.SERVER_PORT,
        capstone_port: int = protocol.CAPSTONE_PORT,
    ) -> None:
        """Remember the loopback endpoints; nothing is opened yet."""
        self.host = host
        self.server_port = server_port
        self.capstone_port = capstone_port
        self.configuration: Configuration | None = None
        self.stats = Statistics()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._server: asyncio.base_events.Server | None = None
        self._sessions: set[_Session] = set()

    @property
    def running(self) -> bool:
        """Whether the listening socket is open."""
        return self._server is not None and self._thread is not None

    def configure(self, configuration: Configuration) -> None:
        """Offer a device; takes effect for the next scan and sample."""
        self.configuration = configuration

    def start(self) -> None:
        """Bind the BLE server port and start serving in a background thread."""
        if self.running:
            return
        ready: dict[str, object] = {}
        event = threading.Event()

        def run() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            try:
                self._server = loop.run_until_complete(self._open())
            except OSError as error:
                ready["error"] = error
                event.set()
                loop.close()
                return
            event.set()
            loop.run_forever()
            loop.run_until_complete(self._shutdown())
            loop.close()

        self.stats = Statistics()
        self._thread = threading.Thread(
            target=run, name="capstone-virtual-ble", daemon=True,
        )
        self._thread.start()
        event.wait(START_TIMEOUT_S)
        if error := ready.get("error"):
            self._thread = None
            self._server = None
            msg = (
                f"Port {self.server_port} is in use, most likely by Capstone's own "
                "Bluetooth service. Close Capstone, start the device, "
                "then open Capstone."
            )
            raise PortBusyError(msg) from error  # type: ignore[misc]

    async def _open(self) -> asyncio.base_events.Server:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((self.host, self.server_port))
        return await asyncio.start_server(self._accept, sock=sock)

    async def _accept(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> None:
        session = _Session(self, writer)
        self._sessions.add(session)
        self.stats.capstone_connected = True
        commands_writer: asyncio.StreamWriter | None = None
        try:
            commands, commands_writer = await asyncio.open_connection(
                self.host,
                self.capstone_port,
            )
            session.spawn(session.advertise())
            session.spawn(self._drain(reader))
            buffer = protocol.FrameBuffer()
            while chunk := await commands.read(65536):
                for packet in buffer.feed(chunk):
                    try:
                        await session.handle(packet)
                    except ValueError as error:
                        self.stats.last_error = f"Bad request from Capstone: {error}"
                await writer.drain()
        except OSError as error:
            self.stats.last_error = f"Capstone connection failed: {error}"
        finally:
            session.stop_stream()
            for task in list(session.tasks):
                task.cancel()
            self._sessions.discard(session)
            self.stats.capstone_connected = bool(self._sessions)
            self.stats.device_connected = False
            writer.close()
            if commands_writer is not None:
                commands_writer.close()

    @staticmethod
    async def _drain(reader: asyncio.StreamReader) -> None:
        while await reader.read(65536):
            pass

    async def _shutdown(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
        for session in list(self._sessions):
            session.stop_stream()
            session.out.close()

    def stop(self) -> None:
        """Close the port and stop the background thread."""
        loop, thread = self._loop, self._thread
        if loop is not None and thread is not None:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(START_TIMEOUT_S)
        self._server = None
        self._thread = None
        self._loop = None
        self.stats.capstone_connected = False
        self.stats.device_connected = False
        self.stats.streaming = False
