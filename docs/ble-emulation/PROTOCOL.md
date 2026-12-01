# Virtual PASCO hardware

## Using it

`capstone_manage_instrument` with `action: "virtual_device"`:

1. `{"operation": "profiles"}` lists the supported devices.
   - Wireless sensors are read from Capstone's `datasheets.xml`.
   - Wired PASPORT sensors are reached through an AirLink, e.g. `airlink-ps-2120`.
2. Start the device **before Capstone opens**. Example:
   ```json
   {"operation": "start", "profile": "PS-2120",
    "models": [{"measurement": "Angle",
                "expression": "A*sin(2*pi*f*t)",
                "parameters": {"A": 1.0, "f": 0.5},
                "noise": "medium"}]}
   ```
3. Open Capstone (`capstone_attach` with `launch: true`).
4. In Hardware Setup, click the listed device, add a graph and record.
5. Use `update` to change the model or noise between runs, and `stop` to close the port.

Models:
- Expressions are written in `t` (seconds from record start) plus named parameters.
- `noise` is Gaussian: `none`, `low` (0.5 % of span), `medium` (2 %) or `high` (6 %).
  `noise_sigma` sets an absolute value instead.

Status of each part:
- Wireless voltage: verified in Capstone.
- Wired Rotary Motion through AirLink: connection verified; the angle scaling of
  4000 counts per revolution has not been checked on a graph yet.
- Other wired PASPORT sensors need entries in `PASPORT_SENSORS`.
- 850/550 USB interfaces cannot be emulated without a virtual USB driver.

# Capstone ↔ BLE server protocol (Capstone 2.13.4, verified 2026-11-30)

Verified end to end: a local stand-in for `CapstoneWinBLEServer_x64.exe` made
Capstone list, connect and record a Wireless Voltage Sensor (PS-3211) and plot
the streamed samples. Prototype: `prototype_fake_ble.py`.

## Transport

- The BLE server listens on `127.0.0.1:5150`; Capstone listens on `127.0.0.1:5151`.
  Fixed ports, no arguments. When Capstone connects to 5150, the server dials 5151.
- Commands arrive on the 5151 socket; replies and events go out on the 5150 socket.
- If a stand-in already owns 5150 when Capstone starts, Capstone's own server
  cannot bind and Capstone talks to the stand-in.
- Frame (Qt `QDataStream`, big endian): `u32 length | i16 type | body`.
  `QString` = `u32 byte length + UTF-16BE` (`0xFFFFFFFF` = null);
  `QByteArray` = `u32 length + bytes`; `bool` = 1 byte; `int` = 4 bytes; `double` = 8 bytes.

## Commands (Capstone → server)

| type | body | meaning |
|---|---|---|
| 1 | – | start scan |
| 2 | – | stop scan |
| 5 | QString name | connect (synchronous; reply type 3) |
| 6 | QString name | disconnect |
| 8 | QString name, int charId, bool on | enable notifications |
| 9 | QString name, int charId, QByteArray data, int len, bool withResponse | write characteristic |
| 13 | QString resourceDir, QString lang | init |

Every command is answered with type 3 `bool ok`.

## Events (server → Capstone)

| type | body | meaning |
|---|---|---|
| 3 | bool | command result |
| 4 | int interfaceId, int sub, int rssi, double age, bool, bool, bool, QString name | advertisement; repeat about every 1 s while scanning |
| 7 | QString name, int status | link status: 0 = disconnected, -1 = error. Do not send it on connect |
| 10 | QString name, int charId, QByteArray data, int len | notification |
| 11 | QString name, int, int | not needed so far |
| 12 | QString name, int 1 | async write completed |

- Advertised name: `<Type> NNN-NNN>XY`. `X` encodes interface ID − 1024 in
  PASCO base-64 (`0-9` → 0–9, `K-Z` → 10–25, `A-J` → 26–35, `a-z` → 36–61).
  Example: `Voltage 123-457>70` is interface 1031 (WirelessVoltage).
- charId = `0x4A00SSCC`: `SS` = service (0 is the interface, 1..4 are sensor
  channels), `CC` = 2 command, 3 response, 4 periodic data, 5 ack.

## PASCO generic commands (written to `0x4A00SS02`)

Responses go to `0x4A00SS03` as `C0 <err> <cmd> <data…>`.

| cmd | name | reply data used by Capstone |
|---|---|---|
| 0x27 | GET_USB_BLE_INFO | connected, uid[3], maxSend, maxRecv, interval u16, heap u16 |
| 0x15 | GET_FIRMWARE_VERSION | major, minor |
| 0x04 | READ_DEVICE_NAME | text |
| 0x18 | REQUEST_BATTERY_INFO | mV u16, percent u16, flags |
| 0x22 | LOG_STATUS | zeros accepted |
| 0x25 | READ_NVR tag count | `count` bytes |
| 0x0E / 0x09 | XFER_BURST_RAM / START_BURST_XFER | factory calibration (unanswered is tolerated) |
| 0x01 (channel) | SET_SAMPLE_PERIOD | `01 <period µs u32> <sampleSize> <flags>` |
| 0x28 (channel) | SET_RANGE | `28 00 00 <range>`: Voltage 1 = ±5 V, 2 = ±15 V |
| 0x29 (channel) | SET_TRIGGER_MODE | |
| 0x06 (service 0) | START_SAMPLING | `06 <channel mask u16>` |
| 0x07 | STOP_SAMPLING | |
| 0x00 | NO-OP keepalive | |

Command names come from the table in Capstone.exe, which starts at
SET_SAMPLE_PERIOD = 0x01.

## Periodic data

- Sent on `0x4A00SS04` as `<seq 0..31> <sample bytes…>`.
- Raw sizes come from `Resources/Sensors/datasheets.xml` (`DataSize`).
- PS-3211: `raw u16 LE`, volts = (raw − 32768) / 32768 × fullScale, where
  fullScale follows the range selected with 0x28.
