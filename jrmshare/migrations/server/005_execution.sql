ALTER TABLE attempts ADD COLUMN details jsonb NOT NULL DEFAULT '{}';
ALTER TABLE attempts ADD COLUMN elapsed double precision;
ALTER TABLE attempts ADD COLUMN performance_key text;
CREATE INDEX attempts_performance ON attempts(performance_key,started DESC) WHERE outcome='RESULT_READY';
ALTER TABLE jobs ADD COLUMN retained_until double precision;
ALTER TABLE jobs ADD COLUMN counted boolean NOT NULL DEFAULT false;
UPDATE jobs SET counted=true WHERE EXISTS (SELECT 1 FROM attempts WHERE attempts.job_id=jobs.id);
ALTER TABLE jobs ADD COLUMN retry_key text;
CREATE TABLE gpu_time (
    day date NOT NULL,
    reason text NOT NULL,
    seconds double precision NOT NULL,
    PRIMARY KEY(day,reason)
);
ALTER TABLE jobs ADD COLUMN upload_started double precision;
ALTER TABLE jobs ADD COLUMN upload_seconds double precision;
