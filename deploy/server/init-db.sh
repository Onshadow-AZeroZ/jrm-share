#!/bin/sh
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<'SQL'
\set app_password `cat /run/secrets/server_password`
\set worker_password `cat /run/secrets/worker_password`
CREATE ROLE jrm_server LOGIN PASSWORD :'app_password';
CREATE ROLE jrm_worker LOGIN PASSWORD :'worker_password';
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO jrm_server;
GRANT USAGE ON SCHEMA public TO jrm_worker;
SQL
