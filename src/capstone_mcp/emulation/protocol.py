# Copyright 2026 Capstone MCP contributors.
"""Wire format between Capstone and its local BLE server process.

Capstone 2.13 delegates Bluetooth to ``CapstoneWinBLEServer_x64.exe``. The two
processes talk over loopback TCP with Qt ``QDataStream`` frames (big endian):
``u32 length | i16 type | body``. See ``docs/ble-emulation/PROTOCOL.md``.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Final

SERVER_PORT: Final = 5150
"""Port the BLE server listens on; Capstone connects to it."""
CAPSTONE_PORT: Final = 5151
"""Port Capstone listens on; the BLE server dials it after accepting."""
NULL_LENGTH: Final = 0xFFFFFFFF


class Command(IntEnum):
    """Requests sent by Capstone."""

    START_SCAN = 1
    STOP_SCAN = 2
    CONNECT = 5
    DISCONNECT = 6
    ENABLE_NOTIFY = 8
    WRITE = 9
    INIT = 13


class Event(IntEnum):
    """Messages sent to Capstone."""

    RESULT = 3
    ADVERTISEMENT = 4
    LINK_STATUS = 7
    NOTIFICATION = 10
    WRITE_COMPLETE = 12


def qstring(text: str | None) -> bytes:
    """Encode a Qt QString."""
    if text is None:
        return struct.pack(">I", NULL_LENGTH)
    data = text.encode("utf-16-be")
    return struct.pack(">I", len(data)) + data


def qbytes(data: bytes) -> bytes:
    """Encode a Qt QByteArray."""
    return struct.pack(">I", len(data)) + data


def frame(message_type: int, body: bytes) -> bytes:
    """Wrap a message body in the QDataStream envelope."""
    payload = struct.pack(">h", message_type) + body
    return struct.pack(">I", len(payload)) + payload


@dataclass
class Reader:
    """Sequential QDataStream reader."""

    data: bytes
    position: int = 0

    def _take(self, count: int) -> bytes:
        end = self.position + count
        if end > len(self.data):
            msg = "Truncated BLE server message."
            raise ValueError(msg)
        chunk = self.data[self.position : end]
        self.position = end
        return chunk

    def int32(self) -> int:
        """Read a signed 32-bit integer."""
        return struct.unpack(">i", self._take(4))[0]

    def int16(self) -> int:
        """Read a signed 16-bit integer."""
        return struct.unpack(">h", self._take(2))[0]

    def boolean(self) -> bool:
        """Read a one-byte boolean."""
        return self._take(1) != b"\x00"

    def qstring(self) -> str | None:
        """Read a QString."""
        length = struct.unpack(">I", self._take(4))[0]
        if length == NULL_LENGTH:
            return None
        return self._take(length).decode("utf-16-be")

    def qbytes(self) -> bytes:
        """Read a QByteArray."""
        length = struct.unpack(">I", self._take(4))[0]
        if length == NULL_LENGTH:
            return b""
        return self._take(length)


@dataclass(frozen=True)
class Request:
    """A decoded Capstone request."""

    command: int
    address: str | None = None
    characteristic: int | None = None
    data: bytes = b""
    enable: bool = False


def decode_request(packet: bytes) -> Request:
    """Decode one complete frame received from Capstone."""
    reader = Reader(packet)
    reader.int32()
    command = reader.int16()
    if command in (Command.CONNECT, Command.DISCONNECT):
        return Request(command, address=reader.qstring())
    if command == Command.ENABLE_NOTIFY:
        address = reader.qstring()
        characteristic = reader.int32() & 0xFFFFFFFF
        return Request(command, address, characteristic, enable=reader.boolean())
    if command == Command.WRITE:
        address = reader.qstring()
        characteristic = reader.int32() & 0xFFFFFFFF
        return Request(command, address, characteristic, reader.qbytes())
    return Request(command)


@dataclass
class FrameBuffer:
    """Split a TCP byte stream into complete frames."""

    pending: bytearray = field(default_factory=bytearray)

    def feed(self, chunk: bytes) -> list[bytes]:
        """Append bytes and return every complete frame."""
        self.pending.extend(chunk)
        frames: list[bytes] = []
        while len(self.pending) >= 4:  # noqa: PLR2004
            size = struct.unpack_from(">I", self.pending)[0] + 4
            if len(self.pending) < size:
                break
            frames.append(bytes(self.pending[:size]))
            del self.pending[:size]
        return frames


def result(ok: bool) -> bytes:  # noqa: FBT001
    """Encode a command result."""
    return frame(Event.RESULT, struct.pack(">?", ok))


def advertisement(name: str, interface_id: int, rssi: int = -55) -> bytes:
    """Encode one scan result."""
    flags = (False, False, False)
    body = struct.pack(">iiid???", interface_id, 0, rssi, 0.0, *flags)
    return frame(Event.ADVERTISEMENT, body + qstring(name))


def notification(address: str, characteristic: int, payload: bytes) -> bytes:
    """Encode a GATT notification."""
    char = struct.pack(">I", characteristic & 0xFFFFFFFF)
    tail = struct.pack(">i", len(payload))
    return frame(Event.NOTIFICATION, qstring(address) + char + qbytes(payload) + tail)


def write_complete(address: str) -> bytes:
    """Encode the asynchronous write completion."""
    return frame(Event.WRITE_COMPLETE, qstring(address) + struct.pack(">i", 1))


def link_lost(address: str) -> bytes:
    """Encode a disconnect notice."""
    return frame(Event.LINK_STATUS, qstring(address) + struct.pack(">i", 0))


# --- PASCO GATT layer -------------------------------------------------------

CHAR_BASE: Final = 0x4A000000
CHAR_COMMAND: Final = 0x02
CHAR_RESPONSE: Final = 0x03
CHAR_DATA: Final = 0x04
RESPONSE_HEADER: Final = 0xC0
SENSOR_ID_EVENT: Final = 0x82


def characteristic(service: int, kind: int) -> int:
    """Return Capstone's characteristic identifier for a PASCO service."""
    return CHAR_BASE | (service << 8) | kind


_ALPHABET: Final = "0123456789KLMNOPQRSTUVWXYZABCDEFGHIJabcdefghijklmnopqrstuvwxyz*#"


def encode_interface_char(interface_id: int) -> str:
    """Encode an interface ID as the PASCO base-64 advertisement character."""
    index = interface_id - 1024
    if not 0 <= index < len(_ALPHABET):
        msg = f"Interface {interface_id} cannot be advertised over BLE."
        raise ValueError(msg)
    return _ALPHABET[index]


def advertised_name(prefix: str, serial: str, interface_id: int) -> str:
    """Build a PASCO advertisement such as ``Voltage 123-457>70``."""
    return f"{prefix} {serial}>{encode_interface_char(interface_id)}0"
