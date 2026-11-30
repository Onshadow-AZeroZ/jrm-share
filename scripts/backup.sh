#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
side=${1:-}
target=${2:-}
[[ $side == client || $side == server ]] && [[ -n $target ]] || { echo "用法：$0 client|server /绝对路径/备份文件" >&2; exit 2; }
[[ $target == /* && ! -e $target ]] || { echo "请提供尚不存在的绝对路径" >&2; exit 2; }
umask 077
set -o noclobber
backup=$(mktemp "${target}.part.XXXXXX")
cleanup() { rm -f "$backup"; }
trap cleanup EXIT
if [[ $side == client ]]; then
  docker compose -f deploy/client/compose.yaml exec -T client sh -c '
    set -eu
    tmp=$(mktemp -d)
    trap "rm -r \"$tmp\"" EXIT
    python -m jrmshare.manage client backup "$tmp/database"
    cat "$tmp/database"
  ' >| "$backup"
else
  docker compose -f deploy/server/compose.yaml exec -T postgres pg_dump -Fc -U jrm_bootstrap -d jrm >| "$backup"
fi
[[ -s $backup ]]
ln "$backup" "$target"
