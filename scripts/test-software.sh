#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export JRM_TEST_VERSION=${JRM_TEST_VERSION:-1.0.0}
export JRM_SERVER_IMAGE="jrm-share-server:$JRM_TEST_VERSION"
export JRM_WORKER_IMAGE="jrm-share-worker:$JRM_TEST_VERSION"
export JRM_SECRETS_DIR="$(mktemp -d)"
compose=(docker compose -p "jrm-share-software-$$")
if [[ ${JRM_TEST_STANDALONE:-0} == 1 ]]; then
  export JRM_DOMAIN=gateway JRM_JASNA_DIR=/fixture/jasna JRM_JASNA_CONFIG=/fixture/config
  export JRM_POSTGRES_IMAGE=${JRM_POSTGRES_IMAGE:-postgres:17-alpine}
  compose+=(-f deploy/server/acr.compose.yaml -f tests/compose.software.yaml -f tests/compose.acr.yaml)
else
  compose+=(-f deploy/server/compose.yaml -f tests/compose.software.yaml)
fi
cleanup() {
  code=$?
  trap - EXIT
  if ((code != 0)); then "${compose[@]}" logs --tail=50 >&2 || true; fi
  "${compose[@]}" down -v --remove-orphans >/dev/null || true
  rm -rf -- "$JRM_SECRETS_DIR"
  exit "$code"
}
trap cleanup EXIT
if [[ ${JRM_TEST_STANDALONE:-0} != 1 ]]; then ./scripts/server-secrets.sh; fi
"${compose[@]}" up -d --no-build --wait postgres server gateway worker
# Initialize the test media volume as the image user. Production uses a media bind mount.
"${compose[@]}" run --rm --no-deps -u 0 client chown 10001:10001 /media/videos
"${compose[@]}" up -d --no-build client
if [[ -n ${JRM_TEST_NETEM_IMAGE:-} ]]; then
  # Apply outbound delay/loss only in this disposable test client's namespace.
  test_client=$("${compose[@]}" ps -q client)
  [[ -n $test_client ]]
  docker run --pull never --rm --network "container:$test_client" --cap-add NET_ADMIN \
    "$JRM_TEST_NETEM_IMAGE" tc qdisc replace dev eth0 root netem limit 10000 delay 250ms loss 0.1% rate 40mbit
  echo "SIMULATED: 250 ms outbound delay, 0.1% outbound loss and 40 Mbit/s (isolated test client)"
fi
tries=0
until "${compose[@]}" exec -T gateway test -f /data/caddy/pki/authorities/local/root.crt; do
  sleep 1
  (( ++tries < 25 )) || exit 1
done
"${compose[@]}" exec -T gateway cat /data/caddy/pki/authorities/local/root.crt |
  "${compose[@]}" exec -T client sh -c 'cat >/tmp/jrm-software-ca.pem'
fixture_password=fixture-password-123456
printf '%s\n%s\n' "$fixture_password" "$fixture_password" |
  "${compose[@]}" exec -T server python -m jrmshare.manage server init-account admin
printf '%s\n%s\n' "$fixture_password" "$fixture_password" |
  "${compose[@]}" exec -T client python -m jrmshare.manage client init-account local

restart_tracker=
if [[ ${JRM_TEST_RESTART:-1} == 1 ]]; then
  (
    signals=(upload)
    if [[ ${JRM_TEST_V2_RESTART:-0} == 1 ]]; then signals+=(v2); fi
    for label in "${signals[@]}"; do
      for ((attempt=0; attempt<125; attempt++)); do
        if "${compose[@]}" exec -T client test -f "/tmp/jrm-software-$label-ready"; then
          "${compose[@]}" restart postgres server
          "${compose[@]}" up -d --no-build --wait postgres server
          "${compose[@]}" exec -T client touch "/tmp/jrm-software-$label-resume"
          break
        fi
        sleep 1
      done
      (( attempt < 125 )) || exit 1
    done
  ) &
  restart_tracker=$!
fi
if [[ ${JRM_TEST_STANDALONE:-0} == 1 ]]; then
  "${compose[@]}" run --rm --no-deps bootstrap
fi
"${compose[@]}" exec -T -e PYTHONPATH=/app -e "JRM_TEST_RESTART=${JRM_TEST_RESTART:-1}" -e "JRM_TEST_V2_RESTART=${JRM_TEST_V2_RESTART:-0}" client python /tests/software.py
if [[ -n $restart_tracker ]]; then
  wait "$restart_tracker"
  "${compose[@]}" restart client
  "${compose[@]}" up -d --no-build client
  "${compose[@]}" exec -T client python -m jrmshare.manage client backup /tmp/jrm-software-backup.sqlite3
  "${compose[@]}" exec -T client python -c '
import sqlite3
with sqlite3.connect("/tmp/jrm-software-backup.sqlite3") as db:
    assert db.execute("SELECT count(*) FROM jobs WHERE state=?", ("COMPLETED",)).fetchone()[0] == 3
print("PASS: PostgreSQL and Server restart resume, Client restart and SQLite backup persistence")'
fi
