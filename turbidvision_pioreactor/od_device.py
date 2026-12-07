# -*- coding: utf-8 -*-
"""Turbid Vision Probe as a Pioreactor OD device (`driver: turbidvision` in od.yaml).

The device acquires probe signals and returns them through Pioreactor's `ODDevice`
contract; the `od_reading` job owns publishing and storage. It can be the primary OD
device or the `auxiliary` device beside the built-in photodiodes:

    driver: photodiodes
    auxiliary:
      driver: turbidvision
      options:
        signals: [measured_reflectance, normalized_reflectance, growth_rate, density]
        growth_model: true

Do not run the standalone `turbidvision_probe` job at the same time; both use the
probe's I2C session, and the shared lock refuses the second owner.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from pioreactor import structs
from pioreactor.exc import HardwareNotFoundError
from pioreactor.utils.timing import current_utc_datetime

from .dashboard_discovery import I2COwnershipError, ProbeI2CLock
from .diagnostics import describe
from .odsensorv2 import (
    ODSENSORV2_ADDR,
    STATUS_CALIBRATED,
    STATUS_ERROR,
    STATUS_JOB_RUNNING,
    ProbeError,
    TurbidVisionProbe,
)
from .routing import REFLECTANCE_TO_PPM

DRIVER_NAME = "turbidvision"
ANGLE = "180"

# Output name -> (channel, scale, calibrated by the probe itself).
# normalized_reflectance and filtered_reflectance are alternatives for channel 2.
SIGNALS: dict[str, tuple[str, str, bool]] = {
    "measured_reflectance": ("1", "reflectance ppm", False),
    "normalized_reflectance": ("2", "normalized reflectance", False),
    "filtered_reflectance": ("2", "filtered reflectance", False),
    "growth_rate": ("3", "growth rate 1/h", True),
    "density": ("4", "density g/L", True),
}
DEFAULT_SIGNALS = ["measured_reflectance"]
KNOWN_OPTIONS = {"address", "signals", "growth_model"}


class TurbidVisionODDevice:
    """Polls a running probe measurement job; read() returns each new reading once."""

    def __init__(self, options: Mapping[str, Any], logger) -> None:
        unknown = set(options) - KNOWN_OPTIONS
        if unknown:
            raise ValueError(f"Unknown turbidvision option(s): {', '.join(sorted(unknown))}.")
        self.logger = logger
        self.address = int(options.get("address", ODSENSORV2_ADDR))
        self.growth_model = bool(options.get("growth_model", False))
        requested = list(options.get("signals", DEFAULT_SIGNALS))
        if not requested:
            raise ValueError("turbidvision `signals` must list at least one signal.")
        bad = [name for name in requested if name not in SIGNALS]
        if bad:
            raise ValueError(
                f"Unknown turbidvision signal(s): {', '.join(bad)}. Choose from {', '.join(SIGNALS)}."
            )
        self._outputs: dict[str, structs.ODSignal] = {}
        self._channel_names: dict[str, str] = {}
        for name in requested:
            channel, scale, calibrated = SIGNALS[name]
            if channel in self._channel_names:
                raise ValueError(
                    f"turbidvision signals `{self._channel_names[channel]}` and `{name}` share "
                    f"channel {channel}; choose one."
                )
            self._outputs[channel] = structs.ODSignal(
                name=name, angle=ANGLE, scale=scale, calibrated=calibrated
            )
            self._channel_names[channel] = name

        self.probe: TurbidVisionProbe | None = None
        self._lock: ProbeI2CLock | None = None
        self._running = False
        self._last_reading_number: int | None = None
        self._warned_missing: set[str] = set()
        self._active_diagnostics: set[tuple[int, int]] = set()

    @property
    def outputs(self) -> Mapping[str, structs.ODSignal]:
        return self._outputs

    def start(self) -> None:
        if self.probe is None:
            self._open()
        assert self.probe is not None
        if self._running:
            return
        status = self.probe.read_status()
        if status & STATUS_JOB_RUNNING:
            self.logger.info("Stopping the Turbid Vision Probe job started from another interface.")
            self.probe.stop_job()
        if "density" in self._channel_names.values() and not (status & STATUS_CALIBRATED):
            self.logger.warning(
                "The Turbid Vision Probe has no calibration loaded, so `density` will not be recorded."
            )
        # Apply both directions so dashboard settings never leak into a Pioreactor run.
        self.probe.set_growth_model(self.growth_model)
        self.probe.set_initial_capture(self.growth_model)
        if self.growth_model:
            self.probe.erase_initial()
        self.probe.start_job()
        self._running = True
        self._last_reading_number = None
        self.logger.info(
            f"Turbid Vision Probe measuring (growth model {'on' if self.growth_model else 'off'})."
        )

    def pause(self) -> None:
        if self.probe is not None and self._running:
            self._running = False
            self.probe.stop_job()

    def close(self) -> None:
        try:
            self.pause()
        except Exception as error:
            self.logger.debug(f"Could not confirm the Turbid Vision Probe stopped: {error}")
        finally:
            self.probe = None
            if self._lock is not None:
                try:
                    self._lock.__exit__(None, None, None)
                finally:
                    self._lock = None

    def _open(self) -> None:
        try:
            lock = ProbeI2CLock(timeout=3.0)
            lock.__enter__()
        except I2COwnershipError as error:
            raise ProbeError(
                "Another task is communicating with the Turbid Vision Probe (is the "
                "`turbidvision_probe` job running?)."
            ) from error
        self._lock = lock
        not_found = "Cannot communicate with the Turbid Vision Probe. Check its power and cable."
        try:
            probe = TurbidVisionProbe(self.address)
            if not probe.test_connection():
                raise HardwareNotFoundError(not_found)
            major, minor = probe.protocol_version()
            if major != 2:
                raise ProbeError(
                    f"Turbid Vision Probe interface {major}.{minor} is not supported; version 2.x is required."
                )
        except (OSError, ValueError) as error:
            self.close()
            raise HardwareNotFoundError(f"{not_found} Detail: {error}") from error
        except Exception:
            self.close()
            raise
        self.probe = probe

    def read(self) -> structs.ODDeviceReadings | None:
        if self.probe is None or not self._running:
            return None
        status = self.probe.read_status()
        if not (status & STATUS_JOB_RUNNING):
            raise ProbeError("The Turbid Vision Probe stopped measuring.")
        self._surface_diagnostics(status)
        if not self.probe.read_reading_quality().usable:
            return None

        # Re-read if a new measurement lands mid-read, so all values come from one reading.
        for _attempt in range(3):
            before = self.probe.read_reading_number()
            if before == self._last_reading_number:
                return None
            values = {channel: self._read_signal(name) for channel, name in self._channel_names.items()}
            if self.probe.read_reading_number() == before:
                break
        else:
            return None

        self._last_reading_number = before
        finite: dict[str, float] = {}
        for channel, value in values.items():
            name = self._channel_names[channel]
            if value is not None and math.isfinite(value):
                finite[channel] = value
            elif name not in self._warned_missing:
                self._warned_missing.add(name)
                self.logger.debug(f"Turbid Vision Probe has no `{name}` value yet; skipping it.")
        if not finite:
            return None
        return structs.ODDeviceReadings(timestamp=current_utc_datetime(), values=finite)

    def _read_signal(self, name: str) -> float | None:
        assert self.probe is not None
        try:
            if name == "measured_reflectance":
                return self.probe.read_measured_reflectance() * REFLECTANCE_TO_PPM
            if name == "normalized_reflectance":
                return self.probe.read_normalized_reflectance()
            if name == "filtered_reflectance":
                return self.probe.read_filtered_reflectance()
            if name == "growth_rate":
                return self.probe.read_growth_rate()
            if name == "density":
                return self.probe.read_calibrated_density()
        except (OSError, ProbeError) as error:
            self.logger.debug(f"Turbid Vision Probe `{name}` read failed: {error}")
            return None
        raise ValueError(name)

    def _surface_diagnostics(self, status: int) -> None:
        assert self.probe is not None
        if not (status & STATUS_ERROR):
            self._active_diagnostics.clear()
            return
        try:
            records = self.probe.active_diagnostics()
        except (OSError, ProbeError):
            return
        current = {(r.code, r.native_code) for r in records if r.severity >= 1}
        for record in records:
            signature = (record.code, record.native_code)
            if record.severity >= 1 and signature not in self._active_diagnostics:
                self.logger.warning(
                    "Turbid Vision Probe diagnostic active: " + describe(record.code, with_recovery=True)
                )
        self._active_diagnostics = current


def create_turbidvision_od_device(options: Mapping[str, Any], logger) -> TurbidVisionODDevice:
    return TurbidVisionODDevice(options, logger)
