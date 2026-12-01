# Copyright 2026 Capstone MCP contributors.
"""Request and result schemas for the virtual device operation."""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field, FiniteFloat

from capstone_mcp.emulation.signals import NoiseLevel
from capstone_mcp.models import Model


class VirtualDeviceOperation(StrEnum):
    """Lifecycle operations for the virtual device."""

    PROFILES = "profiles"
    START = "start"
    UPDATE = "update"
    STATUS = "status"
    STOP = "stop"


class ModelSpec(Model):
    """Theoretical model for one measurement of the device."""

    measurement: str | None = Field(
        default=None,
        description=(
            "Datasheet measurement tag such as Voltage or Angle; "
            "the default measurement if omitted."
        ),
    )
    expression: str = Field(
        description=(
            "Expression in t (seconds from record start) and parameter names, e.g. "
            "'A*exp(-b*t)*sin(2*pi*f*t)'. Functions: sin cos tan asin acos atan atan2 "
            "sinh cosh tanh exp log log10 sqrt abs floor ceil min max sign step; "
            "constants pi e g."
        ),
        min_length=1,
        max_length=2000,
    )
    parameters: dict[str, FiniteFloat] = Field(default_factory=dict)
    noise: NoiseLevel = Field(
        default=NoiseLevel.LOW,
        description=(
            "Gaussian noise as a share of the curve's span: "
            "none 0, low 0.5%, medium 2%, high 6%."
        ),
    )
    noise_sigma: FiniteFloat | None = Field(
        default=None,
        ge=0,
        description=(
            "Absolute noise standard deviation in measurement units; overrides noise."
        ),
    )
    offset_drift_per_s: FiniteFloat = 0.0
    seed: int | None = None


class VirtualDeviceRequest(Model):
    """Start, update, inspect or stop the virtual device."""

    operation: VirtualDeviceOperation
    profile: str | None = Field(
        default=None,
        description=(
            "Profile key or model number from 'profiles', e.g. ps-3211 or PS-2120."
        ),
    )
    models: list[ModelSpec] = Field(default_factory=list, max_length=8)
    serial: str = Field(
        default="123-456",
        pattern=r"^\d{3}-\d{3}$",
        description="Device ID shown in Hardware Setup.",
    )


class ProfileInfo(Model):
    """A device that can be offered to Capstone."""

    key: str
    title: str
    wired: bool
    measurements: list[str]


class VirtualDeviceStatus(Model):
    """Current state of the virtual device server."""

    listening: bool
    profile: str | None = None
    device_title: str | None = None
    advertised_name: str | None = None
    measurements: dict[str, str] = Field(default_factory=dict)
    capstone_connected: bool = False
    device_connected: bool = False
    streaming: bool = False
    samples_sent: int = 0
    runs_started: int = 0
    sample_period_s: float | None = None
    last_error: str | None = None


class VirtualDeviceResult(Model):
    """Outcome of a virtual device operation."""

    operation: VirtualDeviceOperation
    status: VirtualDeviceStatus
    profiles: list[ProfileInfo] | None = None
    next_steps: str | None = None
