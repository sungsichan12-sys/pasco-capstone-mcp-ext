# Copyright 2026 Capstone MCP contributors.
"""Sensor profiles: how a physical value becomes the raw bytes Capstone decodes.

Wireless sensors are described by ``Resources/Sensors/datasheets.xml``; their
conversion chains (RawDigital -> FactoryCal/UserCal/LinearConv/Select/RotaryPos)
are inverted here so that a requested physical value produces the raw sample
Capstone turns back into that value. Wired PASPORT sensors are reached through an
AirLink interface and are listed in :data:`PASPORT_SENSORS`.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING, Final

from defusedxml import ElementTree

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path
    from xml.etree.ElementTree import Element

AIRLINK_INTERFACE_ID: Final = 1024
_USOUND: Final = re.compile(r"^\s*usound\(\[(\d+)\],\s*\[(\d+)\]\)\s*$")


class ProfileError(ValueError):
    """Raised for unknown sensors or measurements that cannot be synthesised."""


@dataclass
class ChannelState:
    """Per-channel settings Capstone sends while configuring sampling."""

    range_code: int | None = None
    sample_size: int | None = None
    accumulators: dict[int, int] = field(default_factory=dict)

    def reset(self) -> None:
        """Clear accumulated counts at the start of a run."""
        self.accumulators.clear()


@dataclass(frozen=True)
class Measurement:
    """One datasheet measurement entry."""

    id: int
    name: str
    unit: str
    kind: str
    inputs: tuple[int, ...] = ()
    params: tuple[float, ...] = ()
    data_size: int = 0
    signed: bool = False
    visible: bool = False
    default: bool = False
    value: float | None = None
    equation: str | None = None


def _floats(text: str | None) -> tuple[float, ...]:
    if not text:
        return ()
    try:
        return tuple(float(part) for part in text.split(","))
    except ValueError:
        return ()


def _ints(text: str | None) -> tuple[int, ...]:
    if not text:
        return ()
    try:
        return tuple(int(part) for part in text.split(","))
    except ValueError:
        return ()


def _two_point(params: tuple[float, ...]) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = params[:4]
    if x2 == x1 or y2 == y1:
        msg = "Degenerate two-point calibration."
        raise ProfileError(msg)
    return x1, y1, x2, y2


@dataclass(frozen=True)
class SensorDefinition:
    """A datasheet sensor with invertible conversion chains."""

    id: int
    tag: str
    model: str
    measurements: Mapping[int, Measurement]

    @property
    def raw_ids(self) -> tuple[int, ...]:
        """IDs of raw measurements in packet order."""
        return tuple(
            sorted(m.id for m in self.measurements.values() if m.kind == "RawDigital"),
        )

    @property
    def sample_size(self) -> int:
        """Bytes per sample for all raw measurements together."""
        return sum(self.measurements[i].data_size for i in self.raw_ids)

    def targets(self) -> list[Measurement]:
        """Visible measurements that can be driven by a model."""
        found = []
        for m in self.measurements.values():
            if not m.visible:
                continue
            try:
                self._root(m.id)
            except ProfileError:
                continue
            found.append(m)
        return sorted(found, key=lambda m: (not m.default, m.id))

    def find(self, name: str) -> Measurement:
        """Find a target measurement by datasheet tag, case-insensitively."""
        key = name.replace(" ", "").casefold()
        for m in self.targets():
            if m.name.casefold() == key:
                return m
        names = [m.name for m in self.targets()]
        msg = f"{self.tag} cannot drive measurement {name!r}; choose one of {names}."
        raise ProfileError(msg)

    def _root(self, measurement_id: int) -> int:
        m = self.measurements[measurement_id]
        if m.kind == "RawDigital":
            return m.id
        if m.kind in {"LinearConv", "FactoryCal", "UserCal", "RotaryPos", "Select"}:
            if not m.inputs:
                msg = f"{m.name} has no input."
                raise ProfileError(msg)
            return self._root(m.inputs[0])
        if m.equation and (match := _USOUND.match(m.equation)):
            return self._root(int(match.group(1)))
        msg = f"{m.name} ({m.kind or m.equation}) is not invertible."
        raise ProfileError(msg)

    def _invert(self, m: Measurement, value: float) -> float:
        """Return the value of ``m``'s input that produces ``value``."""
        if m.kind == "LinearConv":
            a, b = m.params[:2]
            return (value - b) / a
        if m.kind in {"FactoryCal", "UserCal"}:
            x1, y1, x2, y2 = _two_point(m.params)
            return x1 + (value - y1) * (x2 - x1) / (y2 - y1)
        if m.kind == "RotaryPos":
            scale, counts = m.params[:2]
            return value * counts / scale
        if m.equation and (match := _USOUND.match(m.equation)):
            speed = self.measurements[int(match.group(2))].value or 344.0
            return value * 2.0 / speed * 1e6
        msg = f"{m.name} is not invertible."
        raise ProfileError(msg)

    def raw_for(
        self, target: Measurement, value: float, state: ChannelState,
    ) -> tuple[int, float]:
        """Walk from ``target`` down to its raw measurement."""
        current = target
        result = value
        while current.kind != "RawDigital":
            if current.kind == "Select":
                index = (state.range_code or len(current.inputs)) - 1
                index = min(max(index, 0), len(current.inputs) - 1)
                current = self.measurements[current.inputs[index]]
                continue
            result = self._invert(current, result)
            if current.kind == "RotaryPos":
                raw_id = current.inputs[0]
                total = round(result)
                previous = state.accumulators.get(raw_id, 0)
                state.accumulators[raw_id] = total
                return raw_id, float(total - previous)
            source = current.inputs[0] if current.inputs else None
            if source is None and current.equation:
                match = _USOUND.match(current.equation)
                source = int(match.group(1)) if match else None
            if source is None:
                msg = f"{current.name} has no input."
                raise ProfileError(msg)
            current = self.measurements[source]
        return current.id, result

    def encode(
        self,
        values: Mapping[int, float],
        state: ChannelState,
    ) -> bytes:
        """Encode one sample from ``{target measurement id: value}``."""
        raws: dict[int, float] = {}
        for measurement_id, value in values.items():
            raw_id, raw_value = self.raw_for(
                self.measurements[measurement_id], value, state,
            )
            raws[raw_id] = raw_value
        out = bytearray()
        for raw_id in self.raw_ids:
            raw = self.measurements[raw_id]
            out += encode_integer(
                raws.get(raw_id, 0.0), raw.data_size, signed=raw.signed,
            )
        return bytes(out)


def encode_integer(value: float, size: int, *, signed: bool) -> bytes:
    """Clamp and encode a raw count as little-endian bytes."""
    if size <= 0:
        return b""
    bits = 8 * size
    if signed or value < 0:
        low, high = -(1 << (bits - 1)), (1 << (bits - 1)) - 1
        number = min(max(round(value), low), high)
        return number.to_bytes(size, "little", signed=True)
    number = min(max(round(value), 0), (1 << bits) - 1)
    return number.to_bytes(size, "little", signed=False)


def _measurement(element: Element) -> Measurement:
    get = element.get
    value = get("Value")
    try:
        constant = float(value) if value is not None else None
    except ValueError:
        constant = None
    return Measurement(
        id=int(get("ID") or ""),
        name=get("NameTag") or "",
        unit=get("UnitType") or "",
        kind=get("Type") or "",
        inputs=_ints(get("Inputs")),
        params=_floats(get("Params")),
        data_size=int(get("DataSize") or 0),
        signed=get("TwosComp") == "1",
        visible=get("Visible") == "1",
        default=get("IsDefaultMeas") == "1",
        value=constant,
        equation=get("Equation"),
    )


@dataclass(frozen=True)
class InterfaceDefinition:
    """A wireless interface advertised over BLE."""

    id: int
    tag: str
    advertising_name: str
    channels: Mapping[int, int]


@dataclass(frozen=True)
class Datasheets:
    """Parsed wireless sensor and interface definitions."""

    sensors: Mapping[int, SensorDefinition]
    interfaces: Mapping[int, InterfaceDefinition]


def default_datasheet_path() -> Path:
    """Locate ``datasheets.xml`` next to the installed Capstone executable."""
    from capstone_mcp.desktop import EXECUTABLE  # noqa: PLC0415 - optional at import

    return EXECUTABLE.parent / "Resources" / "Sensors" / "datasheets.xml"


_TAG: Final = re.compile(r"<[A-Za-z][^<>]*>")
_ATTRIBUTE: Final = re.compile(r'\s+([A-Za-z_][\w.-]*)\s*=\s*("[^"]*"|\'[^\']*\')')


def _dedupe_attributes(match: re.Match[str]) -> str:
    """Drop repeated attributes; PASCO's file repeats some, which XML forbids."""
    seen: set[str] = set()

    def keep(attribute: re.Match[str]) -> str:
        name = attribute.group(1)
        if name in seen:
            return ""
        seen.add(name)
        return attribute.group(0)

    return _ATTRIBUTE.sub(keep, match.group(0))


def _parse_sensors(root: Element) -> dict[int, SensorDefinition]:
    sensors: dict[int, SensorDefinition] = {}
    for element in root.iter("Sensor"):
        try:
            sensor_id = int(element.get("ID") or "")
        except ValueError:
            continue
        measurements = {}
        for child in element.findall("Measurement"):
            try:
                m = _measurement(child)
            except (TypeError, ValueError):
                continue
            measurements[m.id] = m
        sensors[sensor_id] = SensorDefinition(
            id=sensor_id,
            tag=element.get("Tag") or str(sensor_id),
            model=element.get("Model") or "",
            measurements=measurements,
        )
    return sensors


def _parse_interfaces(root: Element) -> dict[int, InterfaceDefinition]:
    interfaces: dict[int, InterfaceDefinition] = {}
    for element in root.iter("Interface"):
        name = element.get("AdvertisingName")
        try:
            interface_id = int(element.get("ID") or "")
        except ValueError:
            continue
        if not name or interface_id < AIRLINK_INTERFACE_ID:
            continue
        channels = {
            int(channel.get("ID") or 0): int(sensor)
            for channel in element.findall("Channel")
            if (sensor := channel.get("SensorID")) and sensor.isdigit()
        }
        interfaces[interface_id] = InterfaceDefinition(
            id=interface_id,
            tag=element.get("NameTag") or name,
            advertising_name=name,
            channels=channels,
        )
    return interfaces


@cache
def load_datasheets(path: Path | None = None) -> Datasheets:
    """Parse wireless definitions from Capstone's datasheet file."""
    source = path or default_datasheet_path()
    if not source.is_file():
        msg = f"Capstone datasheets were not found at {source}."
        raise ProfileError(msg)
    text = source.read_text(encoding="utf-8", errors="replace")
    try:
        root = ElementTree.fromstring(_TAG.sub(_dedupe_attributes, text))
    except ElementTree.ParseError as error:
        msg = f"Capstone datasheets could not be parsed: {error}."
        raise ProfileError(msg) from error
    return Datasheets(_parse_sensors(root), _parse_interfaces(root))


# --- Wired PASPORT sensors through AirLink ---------------------------------


@dataclass(frozen=True)
class PasportSensor:
    """A wired PASPORT sensor reached through an AirLink interface."""

    model: str
    pasport_id: int
    title: str
    measurements: Mapping[str, str]
    counts_per_revolution: int | None = None

    def encode(self, measurement: str, value: float, state: ChannelState) -> bytes:
        """Encode one sample for the sensor's raw channel."""
        size = state.sample_size or 2
        if self.counts_per_revolution:
            total = round(value * self.counts_per_revolution / (2 * math.pi))
            previous = state.accumulators.get(0, 0)
            state.accumulators[0] = total
            return encode_integer(total - previous, size, signed=True)
        msg = f"{self.model} {measurement} is not supported yet."
        raise ProfileError(msg)


PASPORT_SENSORS: Final[Mapping[str, PasportSensor]] = {
    "PS-2120": PasportSensor(
        model="PS-2120",
        pasport_id=0x046B,
        title="Rotary Motion Sensor",
        measurements={"Angle": "rad"},
        counts_per_revolution=4000,
    ),
}


# --- Device profiles --------------------------------------------------------


@dataclass(frozen=True)
class DeviceProfile:
    """Everything needed to advertise and serve one virtual PASCO device."""

    key: str
    title: str
    advertising_name: str
    interface_id: int
    wired: bool
    sensor: SensorDefinition | None = None
    pasport: PasportSensor | None = None

    def measurement_names(self) -> list[str]:
        """Measurements a model can drive, with units."""
        if self.pasport is not None:
            return [f"{n} ({u})" for n, u in self.pasport.measurements.items()]
        assert self.sensor is not None  # noqa: S101
        return [f"{m.name} ({m.unit})" for m in self.sensor.targets()]

    def resolve(self, name: str | None) -> str:
        """Return the canonical measurement name a model targets."""
        if self.pasport is not None:
            if name is None:
                return next(iter(self.pasport.measurements))
            for key in self.pasport.measurements:
                if key.casefold() == name.replace(" ", "").casefold():
                    return key
            msg = f"{self.title} supports {list(self.pasport.measurements)}."
            raise ProfileError(msg)
        assert self.sensor is not None  # noqa: S101
        if name is None:
            targets = self.sensor.targets()
            if not targets:
                msg = f"{self.title} has no measurement that can be synthesised."
                raise ProfileError(msg)
            return targets[0].name
        return self.sensor.find(name).name

    def encode(self, values: Mapping[str, float], state: ChannelState) -> bytes:
        """Encode one sample from ``{measurement name: value}``."""
        if self.pasport is not None:
            name, value = next(iter(values.items()))
            return self.pasport.encode(name, value, state)
        assert self.sensor is not None  # noqa: S101
        by_id = {self.sensor.find(name).id: value for name, value in values.items()}
        return self.sensor.encode(by_id, state)

    @property
    def sensor_id(self) -> int:
        """Sensor ID reported to Capstone."""
        if self.pasport is not None:
            return self.pasport.pasport_id
        assert self.sensor is not None  # noqa: S101
        return self.sensor.id


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")


def available_profiles(
    datasheets: Datasheets | None = None,
) -> dict[str, DeviceProfile]:
    """Return every supported profile keyed by a stable identifier."""
    profiles: dict[str, DeviceProfile] = {}
    for model, pasport in PASPORT_SENSORS.items():
        key = f"airlink-{_slug(model)}"
        profiles[key] = DeviceProfile(
            key=key,
            title=f"{pasport.title} ({model}) via AirLink",
            advertising_name="AirLink",
            interface_id=AIRLINK_INTERFACE_ID,
            wired=True,
            pasport=pasport,
        )
    try:
        sheets = datasheets or load_datasheets()
    except ProfileError:
        return profiles
    for interface in sheets.interfaces.values():
        if len(interface.channels) != 1:
            continue
        sensor = sheets.sensors.get(next(iter(interface.channels.values())))
        if sensor is None or not sensor.raw_ids or not sensor.targets():
            continue
        key = _slug(sensor.model or sensor.tag)
        profiles.setdefault(
            key,
            DeviceProfile(
                key=key,
                title=f"{sensor.tag} ({sensor.model})" if sensor.model else sensor.tag,
                advertising_name=interface.advertising_name,
                interface_id=interface.id,
                wired=False,
                sensor=sensor,
            ),
        )
    return profiles


def find_profile(key: str, datasheets: Datasheets | None = None) -> DeviceProfile:
    """Find a profile by key or model number (``PS-3211``, ``ps-2120``)."""
    profiles = available_profiles(datasheets)
    slug = _slug(key)
    for candidate in (slug, f"airlink-{slug}"):
        if candidate in profiles:
            return profiles[candidate]
    for profile in profiles.values():
        if slug and slug in _slug(profile.title):
            return profile
    msg = f"Unknown sensor profile {key!r}. Use the 'profiles' operation to list them."
    raise ProfileError(msg)
