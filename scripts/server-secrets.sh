#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../deploy/server"
umask 077
directory=${JRM_SECRETS_DIR:-secrets}
mkdir -p -- "$directory"
set -o noclobber
for f in postgres_password server_password worker_password; do
  if [[ ! -f "$directory/$f" ]]; then openssl rand -hex 32 > "$directory/$f"; fi
done
for role in server worker; do
  if [[ ! -f "$directory/${role}_dsn" ]]; then
    printf 'postgresql://jrm_%s:%s@postgres/jrm\n' "$role" "$(cat "$directory/${role}_password")" > "$directory/${role}_dsn"
  fi
done
# The worker and server read their individual bind-mounted secrets as non-root.
# The enclosing 0700 directory prevents other host users from reading these files.
chmod 0700 "$directory"
chmod 0444 "$directory"/{postgres_password,server_password,worker_password,server_dsn,worker_dsn}
