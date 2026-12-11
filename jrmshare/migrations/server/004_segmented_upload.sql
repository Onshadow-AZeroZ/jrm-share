CREATE TABLE upload_sessions (
    job_id text PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    segment_size integer NOT NULL CHECK (segment_size BETWEEN 4194304 AND 134217728)
);
CREATE TABLE upload_segments (
    job_id text NOT NULL REFERENCES upload_sessions(job_id) ON DELETE CASCADE,
    idx bigint NOT NULL CHECK (idx >= 0),
    length integer NOT NULL CHECK (length > 0),
    sha text NOT NULL,
    committed double precision NOT NULL,
    PRIMARY KEY (job_id, idx)
);
ALTER TABLE jobs ADD COLUMN upload_protocol smallint CHECK (upload_protocol IN (1,2));
