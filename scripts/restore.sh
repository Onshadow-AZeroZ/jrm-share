#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
side=${1:-}
target=${2:-}
[[ -f $target && $target == /* && ${3:-} == --replace-database ]] || {
  echo "用法：$0 client|server /绝对路径/备份文件 --replace-database" >&2; exit 2;
}
case "$side" in
  client)
    compose=(docker compose -f deploy/client/compose.yaml)
    "${compose[@]}" stop client
    "${compose[@]}" run --rm -T --no-deps client python -m jrmshare.manage client restore < "$target"
    "${compose[@]}" up -d client
    ;;
  server)
    compose=(docker compose -f deploy/server/compose.yaml)
    "${compose[@]}" stop server worker
    "${compose[@]}" exec -T postgres pg_restore -U jrm_bootstrap -d jrm --clean --if-exists \
      --single-transaction --exit-on-error < "$target"
    "${compose[@]}" up -d server worker gateway
    ;;
  *) exit 2 ;;
esac
