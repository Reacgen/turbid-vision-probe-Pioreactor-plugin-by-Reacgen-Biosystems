# -*- coding: utf-8 -*-
"""`pio run turbidvision_blank`: take the probe's blank from the Pioreactor.

With OD reading running, the request goes to the OD reading job, which owns the
probe. Otherwise the probe is opened briefly for the blank and released again.
Take the blank with clear medium in the vial, before growth rate starts.
"""
from __future__ import annotations

import json
import threading
from time import sleep

import click
from pioreactor.logging import create_logger
from pioreactor.pubsub import publish, subscribe_and_callback
from pioreactor.utils import is_pio_job_running
from pioreactor.whoami import get_assigned_experiment_name, get_unit_name

from .od_device import TAKE_BLANK, TurbidVisionODDevice

JOB_NAME = "turbidvision_blank"
RESULT_TIMEOUT = 90.0


def _blank_through_od_reading(unit: str, experiment: str) -> tuple[bool, str]:
    prefix = f"pioreactor/{unit}/{experiment}/od_reading"
    done = threading.Event()
    outcome: dict[str, object] = {}

    def on_result(message) -> None:
        try:
            result = json.loads(message.payload)
        except (TypeError, ValueError):
            return
        if isinstance(result, dict) and result.get("action") == TAKE_BLANK:
            outcome.update(result)
            done.set()

    client = subscribe_and_callback(on_result, f"{prefix}/aux_action_result", allow_retained=False)
    try:
        sleep(1.0)  # let the subscription settle before the request
        publish(f"{prefix}/commands/aux_action", TAKE_BLANK)
        if not done.wait(RESULT_TIMEOUT):
            return False, "OD reading did not report a result. Is the Turbid Vision Probe attached?"
    finally:
        client.loop_stop()
        client.disconnect()
    return bool(outcome.get("ok")), str(outcome.get("message") or "")


def _blank_standalone(unit: str, experiment: str, logger) -> str:
    device = TurbidVisionODDevice({}, logger)
    device.set_context(unit, experiment)
    try:
        device.start()
        return device.run_action(TAKE_BLANK)
    finally:
        device.close()


@click.command(name=JOB_NAME)
def click_turbidvision_blank() -> None:
    """Take the Turbid Vision Probe's blank (clear medium in the vial)."""
    unit = get_unit_name()
    experiment = get_assigned_experiment_name(unit)
    logger = create_logger(JOB_NAME, unit=unit, experiment=experiment)
    if is_pio_job_running("od_reading"):
        # OD reading logs the outcome itself; only report it to the caller here.
        ok, message = _blank_through_od_reading(unit, experiment)
        click.echo(f"Turbid Vision Probe blank {'taken' if ok else 'failed'}: {message}", err=not ok)
        if not ok:
            raise click.Abort()
        return
    try:
        message = _blank_standalone(unit, experiment, logger)
    except Exception as error:
        logger.error(f"Turbid Vision Probe blank failed: {error}")
        raise click.Abort() from error
    logger.info(f"Turbid Vision Probe blank taken. {message}".strip())
