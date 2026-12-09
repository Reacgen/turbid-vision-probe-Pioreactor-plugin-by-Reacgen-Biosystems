CREATE TABLE IF NOT EXISTS aux_od_readings (
    experiment TEXT NOT NULL,
    pioreactor_unit TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    od_reading REAL NOT NULL,
    angle INTEGER NOT NULL,
    channel INTEGER CHECK (channel IN (1, 2, 3, 4)) NOT NULL,
    calibrated INTEGER CHECK (calibrated IN (0, 1)) NOT NULL,
    source TEXT NOT NULL,
    signal TEXT NOT NULL,
    FOREIGN KEY (experiment) REFERENCES experiments (
        experiment
    ) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS aux_od_readings_ix
ON aux_od_readings (experiment, pioreactor_unit, channel, timestamp);
