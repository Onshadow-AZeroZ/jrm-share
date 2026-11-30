CREATE TABLE accounts (username TEXT PRIMARY KEY, password TEXT NOT NULL);
CREATE TABLE sessions (
    id TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES accounts ON DELETE CASCADE,
    csrf TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE connections (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL, token TEXT NOT NULL,
    timeout REAL NOT NULL, upload_proxy TEXT, download_proxy TEXT, ca TEXT,
    server_id TEXT, remote_user TEXT, status TEXT, capabilities TEXT, info TEXT
);
CREATE TABLE roots (id TEXT PRIMARY KEY, name TEXT NOT NULL, mount TEXT NOT NULL UNIQUE, writable INTEGER NOT NULL);
CREATE TABLE batches (
    id TEXT PRIMARY KEY, connection_id TEXT NOT NULL REFERENCES connections, name TEXT NOT NULL,
    params TEXT NOT NULL, capability TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0,
    archived INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL
);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches ON DELETE CASCADE,
    root_id TEXT NOT NULL REFERENCES roots, path TEXT NOT NULL, source TEXT NOT NULL,
    params TEXT NOT NULL, metadata TEXT, sha TEXT, state TEXT NOT NULL, error TEXT,
    active TEXT, cancel INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL, updated REAL NOT NULL
);
CREATE INDEX jobs_source_idx ON jobs(root_id,path);
CREATE TABLE attempts (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE, created REAL NOT NULL,
    remote_id TEXT, remote_status TEXT, state TEXT NOT NULL, offset_bytes INTEGER NOT NULL DEFAULT 0,
    result_sha TEXT, result_size INTEGER, result_ext TEXT, acknowledged INTEGER NOT NULL DEFAULT 0,
    error TEXT, submitted INTEGER NOT NULL DEFAULT 0, viewed REAL, speed REAL, next_try REAL NOT NULL DEFAULT 0, retries INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE reviews (
    id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES attempts ON DELETE CASCADE,
    decision TEXT NOT NULL, note TEXT NOT NULL, reviewed REAL NOT NULL
);
CREATE TABLE replacements (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE,
    root_id TEXT NOT NULL REFERENCES roots, destination TEXT NOT NULL, mode TEXT NOT NULL,
    stage TEXT NOT NULL, error TEXT, original TEXT, original_sha TEXT, staged TEXT,
    updated REAL NOT NULL
);
CREATE TABLE presets (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, params TEXT NOT NULL,
    capability TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK (id=1), value TEXT NOT NULL);
CREATE TABLE previews (
    id TEXT PRIMARY KEY, root_id TEXT REFERENCES roots ON DELETE CASCADE, path TEXT,
    attempt_id TEXT REFERENCES attempts ON DELETE CASCADE,
    identity TEXT NOT NULL, state TEXT NOT NULL, size INTEGER, error TEXT, touched REAL NOT NULL
);
