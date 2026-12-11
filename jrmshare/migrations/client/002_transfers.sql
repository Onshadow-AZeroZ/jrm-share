ALTER TABLE connections ADD COLUMN transfer_settings TEXT NOT NULL DEFAULT '{}';
CREATE TABLE download_segments (
    attempt_id TEXT NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    PRIMARY KEY (attempt_id, start)
);
ALTER TABLE attempts ADD COLUMN download_segment_size INTEGER;
CREATE TABLE network_reports (
    connection_id TEXT NOT NULL REFERENCES connections(id) ON DELETE CASCADE,
    route TEXT NOT NULL,
    connections INTEGER NOT NULL,
    size INTEGER NOT NULL,
    report TEXT NOT NULL,
    PRIMARY KEY (connection_id, route, connections, size)
);
