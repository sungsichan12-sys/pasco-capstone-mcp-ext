"""Prototype stand-in for CapstoneWinBLEServer: logs Capstone's commands.

Framing (Qt QDataStream, big endian): uint32 length | int16 type | body.
Server listens on 127.0.0.1:5150; when Capstone connects, the server dials
127.0.0.1:5151. Commands arrive on the 5151 socket; events go out on 5150.
"""
import asyncio
import struct
import sys
import time

LOG = open(sys.argv[1] if len(sys.argv) > 1 else "fake_ble.log", "a", encoding="utf-8")
ANNOUNCE = sys.argv[3:]  # advertised names to report on scan
_f = sys.argv[2].split(",")  # e.g. "-55,0,0,0,1,0,0"
ADV_FIELDS = (int(_f[0]), int(_f[1]), int(_f[2]), float(_f[3]),
              _f[4] == "1", _f[5] == "1", _f[6] == "1")


def log(*a):
    line = f"{time.strftime('%H:%M:%S')} " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def qstring(s):
    if s is None:
        return b"\xff\xff\xff\xff"
    b = s.encode("utf-16-be")
    return struct.pack(">I", len(b)) + b


def qbytes(b):
    return struct.pack(">I", len(b)) + bytes(b)


def frame(msg_type, body):
    payload = struct.pack(">h", msg_type) + body
    return struct.pack(">I", len(payload)) + payload


class Reader:
    def __init__(self, data):
        self.d = data
        self.p = 0

    def i32(self):
        v = struct.unpack_from(">i", self.d, self.p)[0]
        self.p += 4
        return v

    def i16(self):
        v = struct.unpack_from(">h", self.d, self.p)[0]
        self.p += 2
        return v

    def boolean(self):
        v = self.d[self.p] != 0
        self.p += 1
        return v

    def qstring(self):
        n = struct.unpack_from(">I", self.d, self.p)[0]
        self.p += 4
        if n == 0xFFFFFFFF:
            return None
        s = self.d[self.p:self.p + n].decode("utf-16-be")
        self.p += n
        return s

    def qbytes(self):
        n = struct.unpack_from(">I", self.d, self.p)[0]
        self.p += 4
        if n == 0xFFFFFFFF:
            return b""
        b = self.d[self.p:self.p + n]
        self.p += n
        return b


state = {"out": None}


def send(msg_type, body):
    w = state["out"]
    data = frame(msg_type, body)
    if msg_type not in (4, 10):
        log("SEND", msg_type, data.hex())
    w.write(data)


def reply(ok=True):
    send(3, struct.pack(">?", ok))


def announce():
    import os
    global ADV_FIELDS, ANNOUNCE
    if os.path.exists("adv.txt"):
        lines = [ln.strip() for ln in open("adv.txt", encoding="utf-8") if ln.strip()]
        f = lines[0].split(",")
        ADV_FIELDS = (int(f[0]), int(f[1]), int(f[2]), float(f[3]),
                      f[4] == "1", f[5] == "1", f[6] == "1")
        ANNOUNCE = lines[1:]
    for name in ANNOUNCE:
        body = struct.pack(">iiid???", *ADV_FIELDS) + qstring(name)
        send(4, body)


async def handle_command(data):
    r = Reader(data)
    r.i32()
    cmd = r.i16()
    rest = data[r.p:]
    log("CMD", cmd, rest.hex())
    if cmd in (5, 6):
        log("   addr", r.qstring())
    elif cmd == 8:
        log("   addr", r.qstring(), "char", hex(r.i32() & 0xFFFFFFFF), "on", r.boolean())
    elif cmd == 9:
        log("   addr", r.qstring(), "char", hex(r.i32() & 0xFFFFFFFF), "data", r.qbytes().hex(),
            "n", r.i32(), "resp", r.boolean())
    elif cmd == 13:
        log("   s1", r.qstring(), "s2", r.qstring())
    reply(True)
    if cmd == 1:
        state["scanning"] = True
        announce()
    elif cmd == 2:
        state["scanning"] = False
    elif cmd == 5:
        r2 = Reader(data)
        r2.i32(); r2.i16()
        addr = r2.qstring()
        log("   (connect acknowledged synchronously)")
    elif cmd == 8:
        r2 = Reader(data)
        r2.i32(); r2.i16()
        addr = r2.qstring(); char = r2.i32()
    elif cmd == 9:
        r2 = Reader(data)
        r2.i32(); r2.i16()
        addr = r2.qstring(); char = r2.i32(); payload = r2.qbytes()
        await on_write(addr, char, payload)


def notify(addr, char, payload):
    payload = bytes(payload)
    send(10, qstring(addr) + struct.pack(">i", char) + qbytes(payload) + struct.pack(">i", len(payload)))


GENERIC = {
    0x27: bytes([1, 0x39, 0x30, 0x00, 20, 20, 0x18, 0x00, 0x00, 0x10]),
    0x15: bytes([2, 10]),
    0x04: b"",
    0x18: bytes([0x10, 0x0F, 90, 0, 0x04]),
    0x22: bytes(8),
}


async def on_write(addr, char, payload):
    """Device behaviour: answer generic commands on the paired response char."""
    if (char & 0xFF) != 0x02 or not payload:
        log("   (write to", hex(char & 0xFFFFFFFF), "ignored)")
        return
    resp_char = (char & ~0xFF) | 0x03
    cmd = payload[0]
    channel = (char >> 8) & 0xFF
    if cmd == 0x01 and len(payload) >= 5:
        state["period"] = struct.unpack_from("<I", payload, 1)[0]
        log("   period raw", state["period"], "payload", payload.hex())
    elif cmd == 0x06:
        state["streaming"] = True
        mask = struct.unpack_from("<H", payload, 1)[0] if len(payload) >= 3 else 0x2
        for ch in range(1, 5):
            if mask & (1 << ch):
                asyncio.create_task(stream(addr, ch))
                break
    elif cmd == 0x07:
        state["streaming"] = False
    if cmd == 0x25:
        data = bytes(payload[2] if len(payload) > 2 else 1)
    else:
        data = GENERIC.get(cmd, b"")
    await asyncio.sleep(0.02)
    notify(addr, resp_char, bytes([0xC0, 0x00, cmd]) + data)


async def stream(addr, channel):
    """Emit a 1 V, 0.5 Hz sine as raw 16-bit counts on the channel's data char."""
    import math
    period = state.get("period") or 50000
    dt = period / 1e6
    data_char = 0x4A000004 | (channel << 8)
    seq = 0
    t = 0.0
    log("   streaming on", hex(data_char), "dt", dt)
    while state.get("streaming"):
        volts = 1.0 * math.sin(2 * math.pi * 0.5 * t)
        raw = max(0, min(65535, int(round(32768 + volts / 5.0 * 32768))))
        notify(addr, data_char, bytes([seq]) + struct.pack("<H", raw))
        if seq < 3:
            log("   sample", seq, raw)
        seq = (seq + 1) & 0x1F
        t += dt
        await asyncio.sleep(dt)
    log("   streaming stopped")


async def announce_loop():
    while True:
        await asyncio.sleep(1.0)
        if state.get("scanning") and state["out"] is not None:
            announce()


async def command_loop(reader):
    buf = b""
    while True:
        chunk = await reader.read(65536)
        if not chunk:
            log("command socket closed")
            return
        buf += chunk
        while len(buf) >= 4:
            n = struct.unpack_from(">I", buf)[0] + 4
            if len(buf) < n:
                break
            pkt, buf = buf[:n], buf[n:]
            await handle_command(pkt)


async def on_accept(reader, writer):
    log("Capstone connected to 5150")
    state["out"] = writer
    r2, w2 = await asyncio.open_connection("127.0.0.1", 5151)
    log("connected to Capstone 5151")
    asyncio.create_task(drain_unexpected(reader))
    await command_loop(r2)


async def drain_unexpected(reader):
    while True:
        d = await reader.read(65536)
        if not d:
            log("event socket closed")
            return
        log("RX-on-5150", d.hex())


async def main():
    server = await asyncio.start_server(on_accept, "127.0.0.1", 5150)
    log("listening 5150; announce", ANNOUNCE)
    asyncio.create_task(announce_loop())
    async with server:
        await server.serve_forever()


asyncio.run(main())
