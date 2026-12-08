# -*- coding: utf-8 -*-
"""I2C driver for the Reacgen Turbid Vision Probe.

Address 0x69, 400 kHz, little-endian floats. The authoritative interface
reference is ``user_guides/i2c.md`` in the ODSensorV2 repo; this file requires
firmware with Pioreactor mode (**2.3.0** or newer, probe API 2.1).

Transaction shape: write the register address, then read with a repeated START.
Every response is ``[result byte][payload...]``.

    result byte   0x00  ok
                  0x01  unknown register (also: this firmware is too old)
                  0x02  no data yet / cursor past end
                  0x03  no usable value yet (0x27 only)

**The result byte is not the status flags.** Older integration notes described
every read as returning "[status][value]", which led to the belief that the live
status bitfield rides along on every read. It does not. Status comes only from an
explicit read of register 0x20.
"""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from time import monotonic, sleep

from adafruit_bus_device.i2c_device import I2CDevice
from busio import I2C  # type: ignore
from pioreactor import hardware

from .diagnostics import describe

ODSENSORV2_ADDR = 0x69

# --- Result bytes ---
RESP_OK = 0x00
RESP_UNKNOWN_REGISTER = 0x01
RESP_NO_DATA = 0x02
RESP_NO_ADDRESS = 0x03

# --- Read registers ---
REG_PROTOCOL_VERSION = 0x00
REG_READING_QUALITY = 0x19
REG_STATUS = 0x20
REG_HEALTH_SUMMARY = 0x21
REG_DIAGNOSTIC_CURSOR = 0x22
REG_DIAGNOSTIC_RECORD = 0x23
REG_STATUS_EXT = 0x26
REG_NET_INFO = 0x27
REG_COMMAND_RESULT = 0x41
REG_PIO_CAPABILITIES = 0x70
REG_PIO_SESSION_INFO = 0x72
REG_PIO_BLOCK = 0x73
REG_PIO_REFERENCE_STATE = 0x77

# --- Write registers ---
REG_CONTROL = 0x40
REG_PIO_OPEN = 0x71
REG_PIO_HEARTBEAT = 0x74
REG_PIO_CLOSE = 0x75
REG_PIO_REFERENCE = 0x76
REG_PIO_BLANK = 0x78

# --- Pioreactor mode ---
PIO_PROTO_MAJOR = 1
PIO_UNIT_NAME_MAX = 16
PIO_REF_BEGIN = 1
PIO_REF_END = 2
PIO_REF_CLEAR = 3

# Pioreactor block flags (register 0x73)
PIO_FLAG_CALIBRATED = 1 << 0
PIO_FLAG_HAS_BLANK = 1 << 1
PIO_FLAG_REFERENCE_READY = 1 << 2
PIO_FLAG_GROWTH_ACTIVE = 1 << 3
PIO_FLAG_GROWTH_MODEL_LIVE = 1 << 4
PIO_FLAG_BLANK_PENDING = 1 << 5
PIO_FLAG_JOB_RUNNING = 1 << 6
PIO_FLAG_SESSION_ACTIVE = 1 << 7

# Growth-rate basis (register 0x73)
BASIS_NONE = 0
BASIS_DENSITY = 1
BASIS_RELATIVE = 2

# Reference state (register 0x77)
REFERENCE_NONE = 0
REFERENCE_CAPTURING = 1
REFERENCE_READY = 2

# Used only in error messages. Keep these as verb phrases so command failures
# read as plain-language actions instead of exposing protocol command numbers.
COMMAND_NAMES = {
    REG_PIO_OPEN: "start measuring for this Pioreactor",
    REG_PIO_CLOSE: "end the Pioreactor session",
    REG_PIO_REFERENCE: "update its growth-rate reference",
    REG_PIO_BLANK: "take a blank",
}
# --- Status flags (register 0x20). Eight bits, not six. ---
STATUS_JOB_RUNNING = 1 << 0
STATUS_HAS_BLANK = 1 << 1
STATUS_HAS_INITIAL = 1 << 2  # initial-reference capture is OFF by default
STATUS_LASER_PWRCTL_RUNNING = 1 << 3
STATUS_LASER_STABLE = 1 << 4
STATUS_REFLECTANCE_STABLE = 1 << 5
STATUS_ERROR = 1 << 6  # warning-or-higher diagnostic active; read 0x21/0x23
STATUS_CALIBRATED = 1 << 7  # usable LUT present, so 0x12 is meaningful

# --- Extended status (register 0x26) ---
STATUS_EXT_JOB_STOPPED_BY_FAULT = 1 << 0

# --- Network link states (register 0x27) ---
LINK_DOWN = 0
LINK_STA = 1
LINK_AP = 2

# --- Reading quality (register 0x19) ---
QUALITY_UNAVAILABLE = 0
QUALITY_VALID = 1
QUALITY_DEGRADED = 2
QUALITY_INVALID = 3

# --- Command result phases (register 0x41) ---
PHASE_IDLE = 0
PHASE_PENDING = 1
PHASE_COMPLETE = 2
PHASE_NAMES = {
    PHASE_IDLE: "idle",
    PHASE_PENDING: "pending",
    PHASE_COMPLETE: "complete",
}

# How long to wait for the probe's own verdict on a command. These exceed the
# probe's internal budget for the same operation, so its own diagnostic is seen
# rather than a client-side timeout.
DEFAULT_COMMAND_TIMEOUT = 10.0
STOP_COMMAND_TIMEOUT = 20.0
# Opening may first stop a job started from another interface, then start one.
SESSION_OPEN_TIMEOUT = 35.0
# Reference ops and the blank are applied on the probe's next reading; the first
# reading of a freshly started job can take most of 20 s, and a blank also takes a
# fresh ambient measurement.
NEXT_READING_TIMEOUT = 60.0

class ProbeError(Exception):
    """The probe answered, but not with what was asked for."""


class ProbeCommandError(ProbeError):
    """A control command was refused or failed, with the probe's own reason."""

    def __init__(self, message: str, code: int = 0, native_code: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.native_code = native_code


@dataclass
class CommandResult:
    sequence: int
    command: int
    phase: int
    code: int
    native_code: int

    @property
    def complete(self) -> bool:
        return self.phase == PHASE_COMPLETE

    @property
    def ok(self) -> bool:
        return self.complete and self.code == 0


@dataclass
class ReadingQuality:
    quality: int
    diagnostic_code: int

    @property
    def usable(self) -> bool:
        # DEGRADED is still a real measurement, just a noisier one. Only INVALID
        # and UNAVAILABLE should be kept out of the experiment record.
        return self.quality in (QUALITY_VALID, QUALITY_DEGRADED)


@dataclass
class NetInfo:
    link: int
    ipv4: str | None
    mac: str
    hostname: str

    @property
    def connected(self) -> bool:
        return self.link == LINK_STA


@dataclass
class HealthSummary:
    schema_major: int
    schema_minor: int
    highest_severity: int
    active_count: int
    impacts: int
    generation: int


@dataclass
class Diagnostic:
    index: int
    code: int
    severity: int
    source: int
    lifecycle: int
    impacts: int
    native_code: int
    occurrences: int


@dataclass
class PioBlock:
    reading_number: int
    quality: int
    flags: int
    growth_basis: int
    calibration_unit: int
    diagnostic_code: int
    raw_ppm: float
    absolute_filtered: float
    normalized_filtered: float
    growth_rate: float
    age_ms: int

    @property
    def session_active(self) -> bool:
        return bool(self.flags & PIO_FLAG_SESSION_ACTIVE)

    @property
    def job_running(self) -> bool:
        return bool(self.flags & PIO_FLAG_JOB_RUNNING)

    @property
    def usable(self) -> bool:
        return self.quality in (QUALITY_VALID, QUALITY_DEGRADED)


@dataclass
class ReferenceState:
    state: int
    experiment_hash: int
    value: float
    capture_done: int
    capture_total: int

def _i2c_pins() -> tuple[int, int]:
    # Newer Pioreactor releases expose the pins through getters instead of module constants.
    if hasattr(hardware, "get_scl_pin"):
        return hardware.get_scl_pin(), hardware.get_sda_pin()
    return hardware.SCL, hardware.SDA


class TurbidVisionProbe:
    """I2C driver for the Turbid Vision Probe."""

    def __init__(self, address: int = ODSENSORV2_ADDR) -> None:
        comm = I2C(*_i2c_pins())
        self._dev = I2CDevice(comm, address)
        self.address = address

    # ------------------------------------------------------------------
    # transport
    # ------------------------------------------------------------------

    def _read(self, reg: int, n_data_bytes: int) -> tuple[int, bytes]:
        """Write the register address, then read ``1 + n_data_bytes``.

        Repeated START keeps the bus held between the address write and the read,
        matching ``Wire.endTransmission(false)`` + ``requestFrom()`` on Arduino.
        The register bank is pre-populated, so reads are served immediately.
        """
        out = bytearray(1 + n_data_bytes)
        with self._dev as i2c:
            i2c.write_then_readinto(bytes([reg]), out)
        return out[0], bytes(out[1:])

    def _read_float(self, reg: int) -> float:
        result, data = self._read(reg, 4)
        if result != RESP_OK:
            raise ProbeError(
                "The probe could not provide a requested measurement "
                f"(support register 0x{reg:02X}, code 0x{result:02X})."
            )
        value = struct.unpack("<f", data)[0]
        # Reject implausible floats from torn or short reads. NaN passes through:
        # the firmware uses it to mean "value not available yet".
        if math.isinf(value) or (0.0 < abs(value) < 1e-30):
            raise ProbeError(
                "The probe returned a corrupted or incompatible measurement "
                f"({value}; support register 0x{reg:02X}). Check the cable and "
                "probe firmware."
            )
        return value

    def _write(self, payload: bytes) -> None:
        with self._dev as i2c:
            i2c.write(payload)

    # ------------------------------------------------------------------
    # identity and health
    # ------------------------------------------------------------------

    def protocol_version(self) -> tuple[int, int]:
        result, data = self._read(REG_PROTOCOL_VERSION, 2)
        if result != RESP_OK:
            raise ProbeError(
                "The probe could not report its compatibility version "
                f"(support code 0x{result:02X}). Check the cable and probe firmware."
            )
        return data[0], data[1]

    def test_connection(self) -> bool:
        try:
            self.read_status()
            return True
        except Exception:
            return False

    def read_status(self) -> int:
        """Read the live status flags (register 0x20).

        These do **not** come along with data reads; this is a separate
        transaction, and the only way to see the flags.
        """
        result, data = self._read(REG_STATUS, 1)
        if result != RESP_OK:
            raise ProbeError(
                "The probe could not report its current status "
                f"(support code 0x{result:02X})."
            )
        return data[0]

    def read_status_ext(self) -> int:
        result, data = self._read(REG_STATUS_EXT, 1)
        if result != RESP_OK:
            raise ProbeError(
                "The probe stopped, but Pioreactor could not determine why "
                f"(support code 0x{result:02X})."
            )
        return data[0]

    def read_reading_quality(self) -> ReadingQuality:
        result, data = self._read(REG_READING_QUALITY, 3)
        if result != RESP_OK:
            raise ProbeError(
                "The probe could not report whether this measurement is valid "
                f"(support code 0x{result:02X}). This update was skipped."
            )
        return ReadingQuality(data[0], struct.unpack("<H", data[1:3])[0])

    def read_health_summary(self) -> HealthSummary:
        result, data = self._read(REG_HEALTH_SUMMARY, 10)
        if result != RESP_OK:
            raise ProbeError(
                "The probe could not provide its health summary "
                f"(support code 0x{result:02X})."
            )
        impacts = struct.unpack("<H", data[4:6])[0]
        generation = struct.unpack("<I", data[6:10])[0]
        return HealthSummary(data[0], data[1], data[2], data[3], impacts, generation)

    def read_diagnostic(self, index: int) -> Diagnostic | None:
        """Read one active diagnostic record. Returns None past the end."""
        self._write(bytes([REG_DIAGNOSTIC_CURSOR, index & 0xFF]))
        result, data = self._read(REG_DIAGNOSTIC_RECORD, 30)
        if result == RESP_NO_DATA:
            return None
        if result != RESP_OK:
            raise ProbeError(
                "The probe could not provide details for an active problem "
                f"(support code 0x{result:02X})."
            )
        return Diagnostic(
            index=data[0],
            code=struct.unpack("<H", data[1:3])[0],
            severity=data[3],
            source=data[4],
            lifecycle=data[5],
            impacts=struct.unpack("<H", data[6:8])[0],
            native_code=struct.unpack("<i", data[8:12])[0],
            occurrences=struct.unpack("<H", data[20:22])[0],
        )

    def active_diagnostics(self) -> list[Diagnostic]:
        summary = self.read_health_summary()
        records = []
        for i in range(summary.active_count):
            record = self.read_diagnostic(i)
            if record is None:
                break
            records.append(record)
        return records

    def read_net_info(self) -> NetInfo:
        """Read the probe's network address (register 0x27, firmware 2.2.0+).

        Raises :class:`ProbeError` on older firmware, which answers ``0x01`` for a
        register it does not have. Feature-detecting this way is more reliable
        than comparing ``protocol_version``, which does not move for an additive
        register.
        """
        result, data = self._read(REG_NET_INFO, 43)
        if result == RESP_UNKNOWN_REGISTER:
            raise ProbeError(
                "The probe firmware is too old for this plugin. Install probe "
                "firmware 2.2.0 or newer."
            )
        if result not in (RESP_OK, RESP_NO_ADDRESS):
            raise ProbeError(
                "The probe could not report its identity and network address "
                f"(support code 0x{result:02X})."
            )
        link = data[0]
        ipv4 = ".".join(str(b) for b in data[1:5]) if link == LINK_STA else None
        mac = ":".join(f"{b:02x}" for b in data[5:11])
        host = data[11:43]
        nul = host.find(0)
        hostname = host[: nul if nul >= 0 else len(host)].decode("utf-8", "replace")
        return NetInfo(link, ipv4, mac, hostname)

    # ------------------------------------------------------------------
    # commands
    # ------------------------------------------------------------------

    def read_command_result(self) -> CommandResult:
        result, data = self._read(REG_COMMAND_RESULT, 10)
        if result != RESP_OK:
            raise ProbeError(
                "The probe could not report whether the requested operation succeeded "
                f"(support code 0x{result:02X})."
            )
        sequence = struct.unpack("<H", data[0:2])[0]
        code = struct.unpack("<H", data[4:6])[0]
        native = struct.unpack("<i", data[6:10])[0]
        return CommandResult(sequence, data[2], data[3], code, native)

    def send_command(self, cmd: int) -> None:
        """Fire a control command without waiting for its outcome."""
        self._write(bytes([REG_CONTROL, cmd]))

    def _wait_for_command_result(
        self,
        command: int,
        previous_sequence: int,
        timeout: float = DEFAULT_COMMAND_TIMEOUT,
    ) -> CommandResult:
        """Wait for the command-result latch to identify a completed request."""
        deadline = monotonic() + timeout
        last = None
        while monotonic() < deadline:
            try:
                last = self.read_command_result()
            except (OSError, ProbeError):
                sleep(0.1)
                continue
            if (
                last.sequence != previous_sequence
                and last.command == command
                and last.complete
            ):
                if last.code != 0:
                    operation = COMMAND_NAMES.get(command, "complete the requested operation")
                    raise ProbeCommandError(
                        f"The probe could not {operation}: {describe(last.code)}",
                        code=last.code,
                        native_code=last.native_code,
                    )
                return last
            sleep(0.1)
        operation = COMMAND_NAMES.get(command, "complete the requested operation")
        phase = (
            f" Last reported step: {PHASE_NAMES.get(last.phase, str(last.phase))}."
            if last is not None
            else ""
        )
        raise ProbeCommandError(
            f"The probe did not finish {operation} within {timeout:.0f} seconds."
            f"{phase} Try again; restart the probe if it remains busy."
        )

    def send_command_and_confirm(self, cmd: int, timeout: float = DEFAULT_COMMAND_TIMEOUT) -> CommandResult:
        """Fire a control command and wait for the probe's own verdict.

        Poll the command-result latch (0x41), **not** a status bit. A command the
        probe refuses never sets its status bit, so bit-polling turns a specific
        failure -- "the probe is not fitted" -- into an unexplained timeout. That
        was a real defect in the previous integration.
        """
        previous = self.read_command_result()
        self.send_command(cmd)
        return self._wait_for_command_result(cmd, previous.sequence, timeout)

    # ------------------------------------------------------------------
    # Pioreactor mode
    # ------------------------------------------------------------------

    def pio_capabilities(self) -> tuple[int, int, int] | None:
        """(protocol major, minor, feature bits), or None if the firmware has no Pioreactor mode."""
        result, data = self._read(REG_PIO_CAPABILITIES, 4)
        if result == RESP_UNKNOWN_REGISTER:
            return None
        if result != RESP_OK:
            raise ProbeError(
                f"The probe could not report its Pioreactor features (support code 0x{result:02X})."
            )
        return data[0], data[1], struct.unpack("<H", data[2:4])[0]

    def _write_and_confirm(
        self, reg: int, payload: bytes, timeout: float = DEFAULT_COMMAND_TIMEOUT
    ) -> CommandResult:
        previous = self.read_command_result()
        self._write(bytes([reg]) + payload)
        return self._wait_for_command_result(reg, previous.sequence, timeout)

    def open_session(
        self, unit: str, experiment_hash: int, timeout_s: int = 0, wait: float = SESSION_OPEN_TIMEOUT
    ) -> CommandResult:
        """Open (or reopen) a Pioreactor session; the probe starts measuring in Pioreactor mode."""
        name = "".join(c for c in unit if 32 <= ord(c) < 127)[:PIO_UNIT_NAME_MAX].encode("ascii")
        payload = (
            b"PIO"
            + bytes([PIO_PROTO_MAJOR])
            + struct.pack("<HI", timeout_s, experiment_hash & 0xFFFFFFFF)
            + name
        )
        return self._write_and_confirm(REG_PIO_OPEN, payload, wait)

    def heartbeat(self) -> None:
        self._write(bytes([REG_PIO_HEARTBEAT, 0x01]))

    def close_session(self, keep_job: bool = False) -> CommandResult:
        return self._write_and_confirm(
            REG_PIO_CLOSE, bytes([1 if keep_job else 0]), STOP_COMMAND_TIMEOUT
        )

    def _write_and_confirm_with_heartbeat(self, reg: int, payload: bytes, timeout: float) -> CommandResult:
        """Write, then wait for the result while heartbeating, for ops the probe applies on its next reading."""
        previous = self.read_command_result()
        self._write(bytes([reg]) + payload)
        deadline = monotonic() + timeout
        last = None
        while monotonic() < deadline:
            sleep(0.5)
            try:
                self.read_pio_block()
                last = self.read_command_result()
            except (OSError, ProbeError):
                continue
            if last.sequence != previous.sequence and last.command == reg and last.complete:
                if last.code != 0:
                    operation = COMMAND_NAMES.get(reg, "complete the requested operation")
                    raise ProbeCommandError(
                        f"The probe could not {operation}: {describe(last.code)}",
                        code=last.code,
                        native_code=last.native_code,
                    )
                return last
        operation = COMMAND_NAMES.get(reg, "complete the requested operation")
        raise ProbeCommandError(f"The probe could not {operation} within {timeout:.0f} seconds.")

    def reference(self, op: int) -> CommandResult:
        """Growth-session op: PIO_REF_BEGIN, PIO_REF_END or PIO_REF_CLEAR."""
        return self._write_and_confirm_with_heartbeat(REG_PIO_REFERENCE, bytes([op]), NEXT_READING_TIMEOUT)

    def blank(self, timeout: float = NEXT_READING_TIMEOUT) -> CommandResult:
        """Take a blank through the session."""
        return self._write_and_confirm_with_heartbeat(REG_PIO_BLANK, bytes([0x01]), timeout)

    def read_pio_block(self) -> PioBlock:
        """One atomic snapshot of everything the Pioreactor needs. Also a heartbeat."""
        result, data = self._read(REG_PIO_BLOCK, 30)
        if result != RESP_OK:
            raise ProbeError(
                f"The probe could not provide its Pioreactor readings (support code 0x{result:02X})."
            )
        (
            reading_number,
            quality,
            flags,
            basis,
            unit,
            diagnostic,
            raw_ppm,
            absolute,
            normalized,
            growth,
            age_ms,
        ) = struct.unpack("<IBBBBHffffI", data)
        return PioBlock(
            reading_number, quality, flags, basis, unit, diagnostic, raw_ppm, absolute, normalized, growth, age_ms
        )

    def read_reference_state(self) -> ReferenceState:
        result, data = self._read(REG_PIO_REFERENCE_STATE, 13)
        if result != RESP_OK:
            raise ProbeError(
                f"The probe could not report its reference state (support code 0x{result:02X})."
            )
        state, experiment_hash, value, done, total = struct.unpack("<BIfHH", data)
        return ReferenceState(state, experiment_hash, value, done, total)
