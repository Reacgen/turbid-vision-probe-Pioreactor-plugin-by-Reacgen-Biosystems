# -*- coding: utf-8 -*-
"""Turbid Vision Probe as Pioreactor's auxiliary OD device.

Pioreactor attaches the probe automatically when it is connected. While OD reading
runs, the probe is held in a Pioreactor session: it measures in step with the
Pioreactor, follows growth rate for its normalized trace and growth rate, and keeps
its own reference for the experiment.
"""
from __future__ import annotations

import math
import zlib
from collections.abc import Mapping
from time import monotonic
from typing import Any

from pioreactor import structs
from pioreactor.exc import HardwareNotFoundError
from pioreactor.utils.timing import current_utc_datetime

from .calibration import active_pioreactor_calibration, stage_on_probe
from .diagnostics import describe
from .odsensorv2 import (
    BASIS_DENSITY,
    BASIS_RELATIVE,
    CAL_APPLY_DEACTIVATED,
    CAL_APPLY_FAILED,
    CAL_APPLY_IMPORTED,
    CAL_APPLY_SELECTED,
    CALIBRATION_UNITS,
    LINK_AP,
    LINK_STA,
    ODSENSORV2_ADDR,
    PIO_REF_BEGIN,
    PIO_REF_CLEAR,
    PIO_REF_END,
    REFERENCE_READY,
    STATUS_ERROR,
    I2COwnershipError,
    PioBlock,
    ProbeError,
    ProbeI2CLock,
    TurbidVisionProbe,
)

DRIVER_NAME = "turbidvision"
ANGLE = "180"
FIRMWARE_REQUIRED = (
    "Turbid Vision Probe firmware with Pioreactor mode (2.3 or newer) is required. "
    "Update the probe from its dashboard."
)
REOPEN_INTERVAL = 10.0
MODEL_OFF_READINGS = 3
LEGACY_OPTIONS = {"signals", "growth_model"}


def _outputs(growth_calibrated: bool, unit: str | None = None) -> dict[str, structs.ODSignal]:
    first = (
        structs.ODSignal(name="measured_reflectance", angle=ANGLE, scale="reflectance ppm")
        if unit is None
        else structs.ODSignal(name="density", angle=ANGLE, scale=f"density {unit}", calibrated=True)
    )
    return {
        "1": first,
        "2": structs.ODSignal(name="normalized_filtered", angle=ANGLE, scale="normalized"),
        "3": structs.ODSignal(
            name="growth_rate", angle=ANGLE, scale="growth rate 1/h", calibrated=growth_calibrated
        ),
    }


def experiment_hash(experiment: str) -> int:
    return zlib.crc32(experiment.encode("utf-8")) & 0xFFFFFFFF


class TurbidVisionODDevice:
    def __init__(self, options: Mapping[str, Any], logger) -> None:
        unknown = set(options) - {"address"} - LEGACY_OPTIONS
        if unknown:
            raise ValueError(f"Unknown turbidvision option(s): {', '.join(sorted(unknown))}.")
        self.logger = logger
        if set(options) & LEGACY_OPTIONS:
            self.logger.warning(
                "The turbidvision `signals` and `growth_model` options are no longer used; "
                "remove them from od.yaml."
            )
        self.address = int(options.get("address", ODSENSORV2_ADDR))
        self._outputs = _outputs(growth_calibrated=False)
        self.unit = "pioreactor"
        self.experiment = ""
        self.probe: TurbidVisionProbe | None = None
        self._lock: ProbeI2CLock | None = None
        self._running = False
        self._growth = False
        self._basis_logged: int | None = None
        self._last_reading_number: int | None = None
        self._lost_since: float | None = None
        self._next_reopen = 0.0
        self._active_diagnostics: set[tuple[int, int]] = set()
        self._model_off_readings = 0

    @property
    def outputs(self) -> Mapping[str, structs.ODSignal]:
        return self._outputs

    def set_context(self, unit: str, experiment: str) -> None:
        self.unit = unit
        self.experiment = experiment

    # lifecycle

    def start(self) -> None:
        if self.probe is None:
            self._open()
        assert self.probe is not None
        if self._running:
            return
        calibration_staged = self._stage_calibration()
        result = self.probe.open_session(self.unit, experiment_hash(self.experiment))
        self._running = True
        self._last_reading_number = None
        self._lost_since = None
        self.logger.debug(f"Turbid Vision Probe session opened (sequence {result.sequence}).")
        self.logger.info("Turbid Vision Probe measuring in Pioreactor mode.")
        if calibration_staged:
            self._report_calibration()

    def _stage_calibration(self) -> bool:
        assert self.probe is not None
        try:
            if not self.probe.supports_calibration():
                return False
            stage_on_probe(self.probe, active_pioreactor_calibration())
            return True
        except Exception as error:
            self.logger.warning(f"Could not hand the TVP calibration to the probe: {error}")
            return False

    def _report_calibration(self) -> None:
        assert self.probe is not None
        try:
            state = self.probe.read_calibration_state()
        except (OSError, ProbeError) as error:
            self.logger.debug(f"Could not read the Turbid Vision Probe calibration: {error}")
            return
        if state.last_apply == CAL_APPLY_FAILED:
            self.logger.warning(
                "The Turbid Vision Probe could not apply the Pioreactor's TVP calibration: "
                + describe(state.apply_code, with_recovery=True)
            )
        elif state.last_apply in (CAL_APPLY_SELECTED, CAL_APPLY_IMPORTED):
            self.logger.info(f"Turbid Vision Probe switched to calibration `{state.name}`.")
        elif state.last_apply == CAL_APPLY_DEACTIVATED:
            self.logger.info("Turbid Vision Probe calibration removed; the probe is uncalibrated.")
        if state.calibrated:
            self._outputs = _outputs(growth_calibrated=False, unit=state.unit_label)
            self.logger.info(f"Turbid Vision Probe using calibration `{state.name}` ({state.unit_label}).")
        else:
            self.logger.info("Turbid Vision Probe is uncalibrated.")

    def pause(self) -> None:
        if self.probe is not None and self._running:
            self._running = False
            self.probe.close_session(keep_job=False)

    def close(self) -> None:
        try:
            self.pause()
        except Exception as error:
            self.logger.debug(f"Could not confirm the Turbid Vision Probe session ended: {error}")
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
            raise ProbeError("Another task is communicating with the Turbid Vision Probe.") from error
        self._lock = lock
        not_found = "Cannot communicate with the Turbid Vision Probe. Check its power and cable."
        try:
            probe = TurbidVisionProbe(self.address)
            if not probe.test_connection():
                raise HardwareNotFoundError(not_found)
            major, _minor = probe.protocol_version()
            if major != 2 or probe.pio_capabilities() is None:
                raise ProbeError(FIRMWARE_REQUIRED)
        except (OSError, ValueError) as error:
            self.close()
            raise HardwareNotFoundError(f"{not_found} Detail: {error}") from error
        except Exception:
            self.close()
            raise
        self.probe = probe
        self._log_dashboard_address()

    def _log_dashboard_address(self) -> None:
        assert self.probe is not None
        try:
            net = self.probe.read_net_info()
        except (OSError, ProbeError) as error:
            self.logger.debug(f"Could not read the Turbid Vision Probe network address: {error}")
            return
        if net.link == LINK_STA and net.ipv4:
            links = [f"http://{net.hostname}.local"] if net.hostname else []
            links.append(f"http://{net.ipv4}")
            self.logger.info(f"Turbid Vision Probe dashboard: {' or '.join(links)}")
        elif net.link == LINK_AP:
            self.logger.info(
                "Turbid Vision Probe dashboard is in Wi-Fi setup mode: join the probe's hotspot to "
                "connect it to your network."
            )
        else:
            self.logger.info("Turbid Vision Probe dashboard is not on a network: the probe has no Wi-Fi connection.")

    # acquisition

    def read(self) -> structs.ODDeviceReadings | None:
        if self.probe is None or not self._running:
            return None
        block = self.probe.read_pio_block()
        if not (block.session_active and block.job_running):
            self._recover(block)
            return None
        if self._lost_since is not None:
            self.logger.info("Turbid Vision Probe resumed measuring.")
            self._lost_since = None
        self._surface_diagnostics()

        if block.reading_number == self._last_reading_number:
            return None
        self._last_reading_number = block.reading_number
        if not block.usable:
            return None

        calibrated = block.calibrated and math.isfinite(block.density)
        self._outputs = _outputs(
            growth_calibrated=block.growth_basis == BASIS_DENSITY,
            unit=CALIBRATION_UNITS.get(block.calibration_unit, "custom") if calibrated else None,
        )
        candidates = {
            "1": block.density if calibrated else block.raw_ppm,
            "2": block.normalized_filtered,
            "3": block.growth_rate,
        }
        values = {channel: value for channel, value in candidates.items() if math.isfinite(value)}
        if self._growth and math.isfinite(block.growth_rate):
            self._log_basis(block)
        self._check_growth_model(block)
        if not values:
            return None
        return structs.ODDeviceReadings(timestamp=current_utc_datetime(), values=values)  # type: ignore[arg-type]

    def _recover(self, block: PioBlock) -> None:
        """Reopen the session after the probe ended it (timeout, restart, release, fault)."""
        assert self.probe is not None
        now = monotonic()
        if self._lost_since is None:
            self._lost_since = now
            reason = "its session ended" if not block.session_active else "it stopped measuring"
            self.logger.warning(f"Turbid Vision Probe {reason}; reconnecting.")
        if now < self._next_reopen:
            return
        self._next_reopen = now + REOPEN_INTERVAL
        try:
            self.probe.open_session(self.unit, experiment_hash(self.experiment))
            if self._growth:
                self.probe.reference(PIO_REF_BEGIN)
        except (OSError, ProbeError) as error:
            self.logger.debug(f"Turbid Vision Probe reconnect failed: {error}")

    def _check_growth_model(self, block: PioBlock) -> None:
        assert self.probe is not None
        if not (self._growth and block.growth_active and block.reference_ready) or block.growth_model_live:
            self._model_off_readings = 0
            return
        self._model_off_readings += 1
        if self._model_off_readings != MODEL_OFF_READINGS:
            return
        self.logger.warning("Turbid Vision Probe growth model is not running; restarting its growth session.")
        try:
            self.probe.reference(PIO_REF_END)
            self.probe.reference(PIO_REF_BEGIN)
        except (OSError, ProbeError) as error:
            self.logger.warning(f"Turbid Vision Probe could not restart its growth session: {error}")

    def _log_basis(self, block: PioBlock) -> None:
        if self._basis_logged == block.growth_basis:
            return
        self._basis_logged = block.growth_basis
        if block.growth_basis == BASIS_RELATIVE:
            self.logger.info("TVP growth rate is relative (no probe calibration).")
        elif block.growth_basis == BASIS_DENSITY:
            self.logger.info("TVP growth rate is density-based (probe calibration).")

    def _surface_diagnostics(self) -> None:
        assert self.probe is not None
        try:
            if not (self.probe.read_status() & STATUS_ERROR):
                self._active_diagnostics.clear()
                return
            records = self.probe.active_diagnostics()
        except (OSError, ProbeError):
            return
        current = {(r.code, r.native_code) for r in records if r.severity >= 1}
        for record in records:
            if record.severity >= 1 and (record.code, record.native_code) not in self._active_diagnostics:
                log = self.logger.error if record.severity >= 2 else self.logger.warning
                log("Turbid Vision Probe diagnostic active: " + describe(record.code, with_recovery=True))
        self._active_diagnostics = current

    # growth-rate coupling

    def begin_normalization(self) -> None:
        self._growth = True
        self._basis_logged = None
        self._model_off_readings = 0
        if self.probe is not None and self._running:
            self._log_dashboard_address()
            model_was_live = self.probe.read_pio_block().growth_model_live
            self.probe.reference(PIO_REF_BEGIN)
            if not model_was_live:
                self.logger.info("Turbid Vision Probe growth model starts with Growth rate.")
            state = self.probe.read_reference_state()
            if state.state == REFERENCE_READY:
                self.logger.info("Turbid Vision Probe reusing this experiment's reference.")
            else:
                self.logger.info(
                    f"Turbid Vision Probe capturing its reference over {state.capture_total} readings."
                )

    def end_normalization(self) -> None:
        self._growth = False
        if self.probe is not None and self._running:
            self.probe.reference(PIO_REF_END)

    def clear_normalization(self) -> None:
        if self.probe is not None and self._running:
            self.probe.reference(PIO_REF_CLEAR)
            self.logger.info("Turbid Vision Probe forgot this experiment's reference.")

    # blank

    def take_blank(self) -> str:
        if self.probe is None or not self._running:
            raise ProbeError("The Turbid Vision Probe is not measuring.")
        self.probe.blank()
        return "TVP blank stored for this experiment."

    def clear_blank(self) -> str:
        if self.probe is None or not self._running:
            raise ProbeError("The Turbid Vision Probe is not measuring.")
        self.probe.clear_blank()
        return "TVP blank cleared for this experiment."


def create_turbidvision_od_device(options: Mapping[str, Any], logger) -> TurbidVisionODDevice:
    return TurbidVisionODDevice(options, logger)


def detect_turbidvision(options: Mapping[str, Any], logger) -> bool:
    """Read-only: is a probe with Pioreactor mode on the bus?"""
    try:
        with ProbeI2CLock(timeout=3.0):
            probe = TurbidVisionProbe(int(options.get("address", ODSENSORV2_ADDR)))
            major, _minor = probe.protocol_version()
            if major != 2:
                return False
            if probe.pio_capabilities() is None:
                logger.warning(f"A Turbid Vision Probe was found, but it was not attached. {FIRMWARE_REQUIRED}")
                return False
            return True
    except Exception:
        return False
