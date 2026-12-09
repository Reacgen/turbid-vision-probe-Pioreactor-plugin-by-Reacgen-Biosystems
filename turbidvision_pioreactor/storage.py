from __future__ import annotations

from msgspec.json import decode
from pioreactor import structs
from pioreactor.background_jobs.leader.mqtt_to_db_streaming import produce_metadata
from pioreactor.background_jobs.leader.mqtt_to_db_streaming import register_source_to_sink
from pioreactor.background_jobs.leader.mqtt_to_db_streaming import TopicToParserToTable
from pioreactor.web.plugin_registry import register_time_series_source

TABLE = "aux_od_readings"


def parse_aux_od(topic: str, payload: bytes) -> dict:
    metadata = produce_metadata(topic)
    reading = decode(payload, type=structs.AuxODReading)
    return {
        "experiment": metadata.experiment,
        "pioreactor_unit": metadata.pioreactor_unit,
        "timestamp": reading.timestamp,
        "od_reading": reading.od,
        "angle": int(reading.angle),
        "channel": int(reading.channel),
        "calibrated": reading.calibrated,
        "source": reading.source,
        "signal": reading.signal,
    }


def register() -> None:
    register_source_to_sink(
        TopicToParserToTable(
            [f"pioreactor/+/+/od_reading/aux_od{channel}" for channel in (1, 2, 3, 4)],
            parse_aux_od,
            TABLE,
        )
    )
    register_time_series_source(
        TABLE,
        value_column="od_reading",
        partition_by_channel=True,
        extra_columns=("signal",),
    )
