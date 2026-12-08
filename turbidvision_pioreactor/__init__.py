# -*- coding: utf-8 -*-
"""Reacgen Biosystems Turbid Vision Probe support for the Pioreactor.

Registers the probe as Pioreactor's auxiliary OD device. Pioreactor attaches it
automatically when it is connected, and OD reading runs it in Pioreactor mode.

Requires a Pioreactor with auxiliary OD devices and probe firmware 2.3.0 or newer.
"""
from __future__ import annotations

__plugin_name__ = "Turbid Vision Probe"
__plugin_author__ = "Reacgen Biosystems"
__plugin_summary__ = (
    "Optical density, normalized OD and growth rate from a Reacgen Turbid Vision Probe."
)
__plugin_version__ = "0.4.0"
__plugin_homepage__ = (
    "https://github.com/reacgen/turbid-vision-probe-Pioreactor-plugin-by-Reacgen-Biosystems"
)

from pioreactor.od_devices import register_od_device

# Imported for the decorators' registration side effects. Pioreactor discovers
# plugin routes while constructing its native leader and unit API blueprints.
from . import web_routes as _web_routes  # noqa: F401
from .blank import click_turbidvision_blank  # noqa: F401
from .od_device import DRIVER_NAME, create_turbidvision_od_device, detect_turbidvision
from .odsensorv2 import (
    ODSENSORV2_ADDR,  # noqa: F401
    TurbidVisionProbe,  # noqa: F401
)

register_od_device(DRIVER_NAME, create_turbidvision_od_device, auto_detect=detect_turbidvision)
