ALTER TABLE attempts ADD COLUMN retry_remote_id TEXT;
ALTER TABLE attempts ADD COLUMN upload_seconds REAL;
ALTER TABLE attempts ADD COLUMN download_seconds REAL;
