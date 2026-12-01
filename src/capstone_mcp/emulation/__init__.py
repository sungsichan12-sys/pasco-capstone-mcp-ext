# Copyright 2026 Capstone MCP contributors.
"""Virtual PASCO hardware that feeds model-generated samples into Capstone.

Workflow: start a device profile with a theoretical model and noise level, then
open Capstone, connect the device under Hardware Setup and record as usual.
"""

from __future__ import annotations

from capstone_mcp.emulation.models import (
    ModelSpec,
    ProfileInfo,
    VirtualDeviceOperation,
    VirtualDeviceRequest,
    VirtualDeviceResult,
    VirtualDeviceStatus,
)
from capstone_mcp.emulation.profiles import (
    ProfileError,
    available_profiles,
    find_profile,
)
from capstone_mcp.emulation.server import (
    Configuration,
    PortBusyError,
    VirtualHardwareServer,
)
from capstone_mcp.emulation.signals import ExpressionError, SignalModel

__all__ = [
    "ModelSpec",
    "ProfileInfo",
    "VirtualDeviceController",
    "VirtualDeviceOperation",
    "VirtualDeviceRequest",
    "VirtualDeviceResult",
    "VirtualDeviceStatus",
]

NEXT_STEPS = (
    "Open Capstone after the device is listening (capstone_attach with launch=true). "
    "In Hardware Setup click the listed device to connect it, add a graph, then record."
)


class VirtualDeviceController:
    """Owns the single virtual device server for this MCP process."""

    def __init__(self, server: VirtualHardwareServer | None = None) -> None:
        """Use ``server`` (tests) or the default loopback endpoints."""
        self.server = server or VirtualHardwareServer()

    def handle(self, request: VirtualDeviceRequest) -> VirtualDeviceResult:
        """Run one operation and report the resulting status."""
        op = request.operation
        if op == VirtualDeviceOperation.PROFILES:
            profiles = [
                ProfileInfo(
                    key=p.key,
                    title=p.title,
                    wired=p.wired,
                    measurements=p.measurement_names(),
                )
                for p in sorted(
                    available_profiles().values(), key=lambda p: (not p.wired, p.key),
                )
            ]
            return VirtualDeviceResult(
                operation=op, profiles=profiles, status=self.status(),
            )
        if op == VirtualDeviceOperation.STOP:
            self.server.stop()
            self.server.configuration = None
            return VirtualDeviceResult(operation=op, status=self.status())
        if op == VirtualDeviceOperation.STATUS:
            return VirtualDeviceResult(operation=op, status=self.status())
        try:
            configuration = self._configuration(request)
        except (ProfileError, ExpressionError) as error:
            raise ValueError(str(error)) from error
        if op == VirtualDeviceOperation.UPDATE:
            if not self.server.running:
                msg = "No virtual device is running; use operation 'start' first."
                raise ValueError(msg)
            current = self.server.configuration
            if current is not None and current.profile.key != configuration.profile.key:
                msg = "update cannot change the sensor profile; stop and start again."
                raise ValueError(msg)
            self.server.configure(configuration)
            return VirtualDeviceResult(operation=op, status=self.status())
        self.server.configure(configuration)
        try:
            self.server.start()
        except PortBusyError as error:
            raise ValueError(str(error)) from error
        return VirtualDeviceResult(
            operation=op, status=self.status(), next_steps=NEXT_STEPS,
        )

    def _configuration(self, request: VirtualDeviceRequest) -> Configuration:
        if not request.profile:
            msg = "profile is required for start and update."
            raise ValueError(msg)
        if not request.models:
            msg = "models must contain at least one theoretical model."
            raise ValueError(msg)
        profile = find_profile(request.profile)
        models: dict[str, SignalModel] = {}
        for spec in request.models:
            name = profile.resolve(spec.measurement)
            if name in models:
                msg = f"Measurement {name} has more than one model."
                raise ValueError(msg)
            models[name] = SignalModel(
                expression=spec.expression,
                parameters=dict(spec.parameters),
                noise=spec.noise,
                noise_sigma=spec.noise_sigma,
                offset_drift_per_s=spec.offset_drift_per_s,
                seed=spec.seed,
            )
        if profile.pasport is not None and len(models) > 1:
            msg = f"{profile.title} accepts one model."
            raise ValueError(msg)
        return Configuration(profile=profile, models=models, serial=request.serial)

    def status(self) -> VirtualDeviceStatus:
        """Snapshot of the server and device."""
        config = self.server.configuration
        stats = self.server.stats
        return VirtualDeviceStatus(
            listening=self.server.running,
            profile=config.profile.key if config else None,
            device_title=config.profile.title if config else None,
            advertised_name=config.name if config else None,
            measurements={
                name: f"{model.expression} (noise sigma {model.sigma:.4g})"
                for name, model in config.models.items()
            }
            if config
            else {},
            capstone_connected=stats.capstone_connected,
            device_connected=stats.device_connected,
            streaming=stats.streaming,
            samples_sent=stats.samples_sent,
            runs_started=stats.runs_started,
            sample_period_s=stats.sample_period_s,
            last_error=stats.last_error,
        )
