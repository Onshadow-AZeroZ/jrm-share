#!/usr/bin/env bash
set -euo pipefail
[[ $EUID == 0 ]] || exit 2
repo=$(cd "$(dirname "$0")/.." && pwd)
runner=/opt/jrm-native-worker
[[ -x $runner/venv/bin/python ]] || { echo 'Native Worker is not installed.' >&2; exit 1; }
source "$repo/scripts/native-venv.sh"
prepare_native_venv "$runner/venv"
"$runner/venv/bin/python" -m pip install -r "$repo/requirements.txt"
systemctl stop jrm-native-worker
install -m 0644 "$repo"/jrmshare/*.py "$runner/jrmshare/"
install -m 0644 "$repo/deploy/native/jrm-native-worker.service" /etc/systemd/system/
systemctl daemon-reload
systemctl start jrm-native-worker
