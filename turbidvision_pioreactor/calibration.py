# -*- coding: utf-8 -*-
from __future__ import annotations

import uuid
from collections.abc import Callable
from time import sleep
from typing import Any
from typing import ClassVar

from msgspec import to_builtins
from pioreactor import structs
from pioreactor.calibrations import list_of_calibrations_by_device
from pioreactor.calibrations import load_active_calibration
from pioreactor.calibrations.registry import CalibrationProtocol
from pioreactor.calibrations.registry import SessionCleanupExecutor
from pioreactor.calibrations.review import column
from pioreactor.calibrations.review import ReviewDataStep
from pioreactor.calibrations.review import select_rows
from pioreactor.calibrations.session_flow import fields
from pioreactor.calibrations.session_flow import run_session_in_cli
from pioreactor.calibrations.session_flow import SessionContext
from pioreactor.calibrations.session_flow import SessionStep
from pioreactor.calibrations.session_flow import StepRegistry
from pioreactor.calibrations.session_flow import steps
from pioreactor.calibrations.structured_session import CalibrationSession
from pioreactor.calibrations.structured_session import CalibrationStep
from pioreactor.calibrations.structured_session import utc_iso_timestamp
from pioreactor.calibrations.utils import stop_calibration_jobs
from pioreactor.config import config
from pioreactor.logging import create_logger
from pioreactor.utils import is_pio_job_running
from pioreactor.utils.timing import current_utc_datestamp
from pioreactor.utils.timing import current_utc_datetime
from pioreactor.whoami import get_testing_experiment_name
from pioreactor.whoami import get_unit_name
from pioreactor.whoami import is_testing_env

from .odsensorv2 import I2COwnershipError
from .odsensorv2 import ProbeI2CLock
from .odsensorv2 import CALIBRATION_UNITS
from .odsensorv2 import ODSENSORV2_ADDR
from .odsensorv2 import PIO_CAL_MAX_POINTS
from .odsensorv2 import PIO_CAL_MAX_SAMPLES
from .odsensorv2 import ProbeCommandError
from .odsensorv2 import ProbeError
from .odsensorv2 import TurbidVisionProbe

CALIBRATION_DEVICE = "turbidvision"
REFLECTANCE_TO_PPM = 1e6
SIGNAL_LABEL = "Reflectance (ppm)"
UNIT_CODES = {label: code for code, label in CALIBRATION_UNITS.items()}
DEFAULT_UNIT = "OD600"
DEFAULT_SAMPLES = 10
INVALID_STATE_CODE = 0x0102


class TurbidVisionCalibration(structs.CalibrationBase, kw_only=True, tag="turbidvision"):
    probe_unit: str
    measured_reflectance: list[float]
    variances: list[float]
    x: str = DEFAULT_UNIT
    y: str = SIGNAL_LABEL

    def probe_points(self) -> list[tuple[float, float, float]]:
        mask = self.included or [True] * len(self.measured_reflectance)
        return [
            (float(ground_truth), float(measured), float(variance))
            for ground_truth, measured, variance, keep in zip(
                self.recorded_data["x"], self.measured_reflectance, self.variances, mask
            )
            if keep
        ]


def active_pioreactor_calibration() -> TurbidVisionCalibration | None:
    calibration = load_active_calibration(CALIBRATION_DEVICE)
    return calibration if isinstance(calibration, TurbidVisionCalibration) else None


def stage_on_probe(probe: TurbidVisionProbe, calibration: TurbidVisionCalibration | None) -> None:
    if calibration is None:
        probe.stage_uncalibrated()
    else:
        probe.stage_calibration(
            calibration.calibration_name, UNIT_CODES[calibration.probe_unit], calibration.probe_points()
        )


def _with_probe[T](action: Callable[[TurbidVisionProbe], T]) -> T:
    try:
        with ProbeI2CLock(timeout=10.0):
            probe = TurbidVisionProbe(ODSENSORV2_ADDR)
            if not probe.supports_calibration():
                raise ValueError(
                    "Turbid Vision Probe firmware 2.4 or newer is required to calibrate from the "
                    "Pioreactor. Update the probe from its dashboard."
                )
            return action(probe)
    except I2COwnershipError as error:
        raise ValueError("Another task is communicating with the Turbid Vision Probe.") from error
    except OSError as error:
        raise ValueError(
            f"Cannot communicate with the Turbid Vision Probe. Check its power and cable. Detail: {error}"
        ) from error


def _measure(samples: int) -> tuple[float, float]:
    def measure(probe: TurbidVisionProbe) -> tuple[float, float]:
        try:
            mean, variance, good = probe.measure_standard(samples)
        except ProbeCommandError as error:
            if error.code == INVALID_STATE_CODE:
                raise ValueError(
                    "The Turbid Vision Probe is measuring. Stop the job on its dashboard, then measure again."
                ) from error
            raise ValueError(str(error)) from error
        if good == 0:
            raise ValueError("The Turbid Vision Probe gave no valid reading. Check that the probe is fitted.")
        return mean, variance

    return _with_probe(measure)


def _with_stirring[T](rpm: float, experiment: str, measure: Callable[[], T]) -> T:
    if rpm == 0:
        return measure()

    from pioreactor.background_jobs.stirring import start_stirring

    with start_stirring(target_rpm=rpm, unit=get_unit_name(), experiment=experiment) as stirrer:
        stirrer.block_until_rpm_is_close_to_target(abs_tolerance=120)
        if not is_testing_env():
            sleep(1.0)
        return measure()


def _push_to_probe(calibration: TurbidVisionCalibration) -> str:
    def push(probe: TurbidVisionProbe) -> str:
        stage_on_probe(probe, calibration)
        probe.commit_calibration()
        return probe.read_calibration_state().name

    return _with_probe(push)


def _calibration_curve(x: list[float], y: list[float]) -> structs.CalibrationCurveData:
    from pioreactor.utils.polys import poly_fit
    from pioreactor.utils.splines import spline_fit_interpolating

    try:
        return spline_fit_interpolating(x, y)
    except Exception:
        return poly_fit(x, y, degree=1)


def start_tvp_session(target_device: str) -> CalibrationSession:
    if any(is_pio_job_running(["stirring", "od_reading"])):
        raise ValueError("Both stirring and OD reading must be off before starting.")
    now = utc_iso_timestamp()
    return CalibrationSession(
        session_id=str(uuid.uuid4()),
        protocol_name=TurbidVisionStandardsProtocol.protocol_name,
        target_device=target_device,
        status="in_progress",
        step_id=Intro.step_id,
        data={
            "experiment": get_testing_experiment_name(),
            "rpm": config.getfloat("stirring.config", "initial_target_rpm", fallback=500.0),
            "unit": DEFAULT_UNIT,
            "samples": DEFAULT_SAMPLES,
            "values": [],
            "measured": [],
            "variances": [],
        },
        created_at=now,
        updated_at=now,
    )


def _table(ctx: SessionContext) -> dict[str, Any]:
    unit = ctx.data["unit"]
    return {
        "title": "Standards recorded so far",
        "columns": ["Standard", unit, SIGNAL_LABEL],
        "rows": [
            [str(index + 1), value, measured * REFLECTANCE_TO_PPM]
            for index, (value, measured) in enumerate(zip(ctx.data["values"], ctx.data["measured"]))
        ],
    }


class Intro(SessionStep):
    step_id = "intro"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        return steps.info(
            "Turbid Vision Probe calibration",
            (
                "This routine calibrates the Turbid Vision Probe against standards of known value. "
                "The calibration is saved on the Pioreactor and on the probe, and the probe uses it "
                "for its density, normalized trace and growth rate. You will need:\n"
                "1. A Pioreactor with the Turbid Vision Probe fitted.\n"
                "2. Two or more standards of known value (for example OD600) in Pioreactor vials, "
                "with stir bars.\n"
                "OD reading and stirring must be off. The probe's own job must be stopped."
            ),
        )

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        return NameInput() if ctx.inputs.has_inputs else None


class NameInput(SessionStep):
    step_id = "name_input"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        default = ctx.data.setdefault("default_name", f"tvp-cal-{current_utc_datestamp()}")
        return steps.form(
            "Name calibration",
            "Provide a name for this calibration. The probe shows its first 23 characters.",
            [fields.str("calibration_name", label="Calibration name", default=default)],
        )

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        name = ctx.inputs.str("calibration_name", default=ctx.data["default_name"])
        if name in set(list_of_calibrations_by_device(CALIBRATION_DEVICE)):
            ctx.data["pending_name"] = name
            return NameOverwriteConfirm()
        ctx.data["calibration_name"] = name
        return Setup()


class NameOverwriteConfirm(SessionStep):
    step_id = "name_overwrite_confirm"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        return steps.form(
            "Name already exists",
            f"Calibration name '{ctx.data['pending_name']}' already exists. Overwrite it?",
            [fields.bool("overwrite", label="Overwrite existing calibration?", default=False)],
        )

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        pending = ctx.data.pop("pending_name")
        if ctx.inputs.bool("overwrite", default=False):
            ctx.data["calibration_name"] = pending
            return Setup()
        return NameInput()


class Setup(SessionStep):
    step_id = "setup"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        return steps.form(
            "Calibration setup",
            "Choose the unit of your standards, how many standards you have, and how many probe "
            "readings to average for each one.",
            [
                fields.choice("unit", list(UNIT_CODES), label="Unit", default=ctx.data["unit"]),
                fields.int(
                    "sample_count",
                    label="Number of standards",
                    minimum=2,
                    maximum=PIO_CAL_MAX_POINTS,
                    min_error_msg="Use at least two standards.",
                ),
                fields.int(
                    "samples",
                    label="Readings per standard",
                    minimum=1,
                    maximum=PIO_CAL_MAX_SAMPLES,
                    default=ctx.data["samples"],
                ),
                fields.float("rpm", label="Stirring RPM", default=ctx.data["rpm"], minimum=0, maximum=10000),
            ],
        )

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        ctx.data["unit"] = ctx.inputs.choice("unit", list(UNIT_CODES), default=DEFAULT_UNIT)
        ctx.data["sample_count"] = ctx.inputs.int("sample_count", minimum=2, maximum=PIO_CAL_MAX_POINTS)
        ctx.data["samples"] = ctx.inputs.int("samples", minimum=1, maximum=PIO_CAL_MAX_SAMPLES)
        ctx.data["rpm"] = ctx.inputs.float("rpm", minimum=0)
        return PlaceStandard()


class PlaceStandard(SessionStep):
    step_id = "place_standard"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        index = len(ctx.data["values"]) + 1
        message = f"Place standard vial {index} of {ctx.data['sample_count']} with a stir bar into the Pioreactor."
        step = steps.info(f"Place standard {index} of {ctx.data['sample_count']}", message)
        step.metadata = {
            "image": {"src": "/static/svgs/place-standard-arrow-pioreactor.svg", "alt": message, "caption": message}
        }
        return step

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        return MeasureStandard() if ctx.inputs.has_inputs else None


class MeasureStandard(SessionStep):
    step_id = "measure_standard"

    def render(self, ctx: SessionContext) -> CalibrationStep:
        index = len(ctx.data["values"]) + 1
        unit = ctx.data["unit"]
        step = steps.form(
            f"Record standard {index} of {ctx.data['sample_count']}",
            f"Enter the {unit} value of standard vial {index}. Then press Measure standard: the probe "
            f"averages {ctx.data['samples']} readings, about {max(1, round(ctx.data['samples'] * 14 / 60))} "
            "minute(s).",
            [fields.float("value", label=f"{unit} value", minimum=0)],
        )
        step.metadata = {"primary_action_label": "Measure standard", "table": _table(ctx)}
        return step

    def advance(self, ctx: SessionContext) -> SessionStep | None:
        value = ctx.inputs.float("value", minimum=0)
        mean, variance = _with_stirring(
            ctx.data["rpm"], ctx.data["experiment"], lambda: _measure(ctx.data["samples"])
        )
        ctx.data["values"].append(value)
        ctx.data["measured"].append(mean)
        ctx.data["variances"].append(variance)
        if len(ctx.data["values"]) >= ctx.data["sample_count"]:
            return ReviewStandards()
        return PlaceStandard()


class ReviewStandards(ReviewDataStep):
    def columns(self, ctx: SessionContext) -> list[dict[str, Any]]:
        return [
            column("standard", "Standard"),
            column("value", ctx.data["unit"], editable=True, minimum=0),
            column("reflectance", SIGNAL_LABEL),
        ]

    def rows(self, ctx: SessionContext) -> list[dict[str, Any]]:
        return [
            {"standard": str(index + 1), "value": value, "reflectance": measured * REFLECTANCE_TO_PPM}
            for index, (value, measured) in enumerate(zip(ctx.data["values"], ctx.data["measured"]))
        ]

    def apply_edits(self, ctx: SessionContext, index: int, row: dict[str, Any]) -> None:
        ctx.data["values"][index] = row["value"]

    def chart(self, ctx: SessionContext, included: list[int]) -> dict[str, Any] | None:
        values = select_rows(ctx.data["values"], included)
        ppm = [measured * REFLECTANCE_TO_PPM for measured in select_rows(ctx.data["measured"], included)]
        if not values:
            return None
        series: dict[str, Any] = {
            "id": "tvp",
            "label": "Turbid Vision Probe",
            "points": [{"x": float(x), "y": float(y)} for x, y in zip(values, ppm)],
            "curve": None,
        }
        try:
            series["curve"] = to_builtins(_calibration_curve(values, ppm))
        except Exception:
            pass
        return {"title": "Calibration curve", "x_label": ctx.data["unit"], "y_label": SIGNAL_LABEL, "series": [series]}

    def save(self, ctx: SessionContext, included: list[int]) -> None:
        values = list(ctx.data["values"])
        measured = list(ctx.data["measured"])
        ppm = [m * REFLECTANCE_TO_PPM for m in measured]
        mask = [index in included for index in range(len(values))]
        calibration = TurbidVisionCalibration(
            calibration_name=ctx.data["calibration_name"],
            calibrated_on_pioreactor_unit=get_unit_name(),
            created_at=current_utc_datetime(),
            curve_data_=_calibration_curve(select_rows(values, included), select_rows(ppm, included)),
            recorded_data={"x": values, "y": ppm},
            included=mask,
            probe_unit=ctx.data["unit"],
            measured_reflectance=measured,
            variances=list(ctx.data["variances"]),
            x=ctx.data["unit"],
        )
        link = ctx.store_calibration(calibration, CALIBRATION_DEVICE)
        logger = create_logger("calibrations", experiment="$experiment")
        try:
            probe_name = _push_to_probe(calibration)
            logger.info(f"Turbid Vision Probe now uses calibration `{probe_name}`.")
        except (ValueError, ProbeError) as error:
            logger.warning(
                f"Calibration `{calibration.calibration_name}` was saved, but the Turbid Vision Probe did not "
                f"take it yet: {error} It is applied the next time OD reading starts."
            )
        ctx.complete({"calibrations": [link]})


_STEPS: StepRegistry = {
    Intro.step_id: Intro,
    NameInput.step_id: NameInput,
    NameOverwriteConfirm.step_id: NameOverwriteConfirm,
    Setup.step_id: Setup,
    PlaceStandard.step_id: PlaceStandard,
    MeasureStandard.step_id: MeasureStandard,
    ReviewStandards.step_id: ReviewStandards,
}


class TurbidVisionStandardsProtocol(CalibrationProtocol[str]):
    target_device = CALIBRATION_DEVICE
    protocol_name = "tvp_standards"
    title = "Turbid Vision Probe calibration using standards"
    description = "Calibrate the Turbid Vision Probe against two or more standards of known value."
    requirements = ("Standards of known value", "Vials", "Stir bars")
    step_registry: ClassVar[StepRegistry] = _STEPS

    @classmethod
    def start_session(cls, target_device: str) -> CalibrationSession:
        return start_tvp_session(target_device)

    @classmethod
    def on_session_abort(
        cls,
        session: CalibrationSession,
        executor: SessionCleanupExecutor | None = None,
    ) -> None:
        stop_calibration_jobs(session.data["experiment"], "stirring")

    def run(  # type: ignore[override]
        self, target_device: str, *args, **kwargs
    ) -> structs.CalibrationBase | list[structs.CalibrationBase]:
        return run_session_in_cli(_STEPS, start_tvp_session(target_device))
