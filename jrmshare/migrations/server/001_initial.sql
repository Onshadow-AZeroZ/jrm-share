CREATE TABLE accounts (
    username text PRIMARY KEY, password text NOT NULL
);
CREATE TABLE sessions (
    id text PRIMARY KEY, username text NOT NULL REFERENCES accounts ON DELETE CASCADE,
    csrf text NOT NULL, expires double precision NOT NULL
);
CREATE TABLE users (
    id text PRIMARY KEY, name text UNIQUE NOT NULL, note text NOT NULL DEFAULT '',
    enabled boolean NOT NULL DEFAULT true, paused boolean NOT NULL DEFAULT false,
    expires double precision, priority integer NOT NULL DEFAULT 0,
    quotas jsonb NOT NULL DEFAULT '{}', last_seen double precision
);
CREATE TABLE tokens (
    id text PRIMARY KEY, user_id text NOT NULL REFERENCES users ON DELETE CASCADE,
    name text NOT NULL, digest text UNIQUE NOT NULL, created double precision NOT NULL,
    expires double precision, last_seen double precision, revoked boolean NOT NULL DEFAULT false
);
CREATE TABLE config (id integer PRIMARY KEY CHECK (id=1), value jsonb NOT NULL);
CREATE TABLE worker (id integer PRIMARY KEY CHECK (id=1), heartbeat double precision NOT NULL, data jsonb NOT NULL);
CREATE TABLE jobs (
    id text PRIMARY KEY, user_id text NOT NULL REFERENCES users,
    request_key text NOT NULL, request_hash text NOT NULL,
    name text NOT NULL, size bigint NOT NULL CHECK (size > 0), sha text NOT NULL,
    metadata jsonb NOT NULL, params jsonb NOT NULL, capability text NOT NULL, profile jsonb NOT NULL,
    state text NOT NULL, created double precision NOT NULL, updated double precision NOT NULL,
    seen double precision NOT NULL, priority integer NOT NULL DEFAULT 0,
    lease double precision, reserved bigint NOT NULL DEFAULT 0, offset_bytes bigint NOT NULL DEFAULT 0,
    result_size bigint, result_sha text, result_meta jsonb, progress jsonb, error text,
    cancel boolean NOT NULL DEFAULT false, cleaned boolean NOT NULL DEFAULT false,
    execution_id text, finished double precision, acknowledged double precision,
    UNIQUE(user_id, request_key)
);
CREATE INDEX jobs_queue_idx ON jobs(state,created);
CREATE INDEX jobs_user_idx ON jobs(user_id,created);
CREATE UNIQUE INDEX jobs_gpu_exclusion ON jobs ((1)) WHERE state IN ('RUNNING','VERIFYING_OUTPUT');
CREATE TABLE attempts (
    id text PRIMARY KEY, job_id text NOT NULL REFERENCES jobs, started double precision NOT NULL,
    heartbeat double precision NOT NULL, finished double precision, outcome text
);
CREATE INDEX attempts_job_idx ON attempts(job_id,started);
CREATE TABLE usage (
    user_id text NOT NULL REFERENCES users, day date NOT NULL,
    started bigint NOT NULL DEFAULT 0, succeeded bigint NOT NULL DEFAULT 0,
    failed bigint NOT NULL DEFAULT 0, gpu double precision NOT NULL DEFAULT 0,
    uploaded bigint NOT NULL DEFAULT 0, downloaded bigint NOT NULL DEFAULT 0,
    PRIMARY KEY(user_id,day)
);
CREATE TABLE audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, occurred double precision NOT NULL,
    actor text NOT NULL, action text NOT NULL, target text NOT NULL
);
CREATE TABLE fairness (
    kind text NOT NULL, user_id text NOT NULL REFERENCES users ON DELETE CASCADE,
    served bigint NOT NULL, PRIMARY KEY(kind,user_id)
);
CREATE SEQUENCE fair_order;
