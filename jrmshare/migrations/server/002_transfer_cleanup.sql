ALTER TABLE jobs ADD COLUMN download_until double precision;
ALTER TABLE jobs ADD COLUMN download_active integer NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN cleanup_error text;
ALTER TABLE jobs ADD COLUMN cleanup_after double precision;
CREATE TABLE transfer_clock (
    user_id text NOT NULL REFERENCES users,
    direction text NOT NULL CHECK (direction IN ('up','down')),
    occupied_until double precision NOT NULL,
    PRIMARY KEY (user_id,direction)
);
