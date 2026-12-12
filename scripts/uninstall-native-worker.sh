#!/usr/bin/env bash
set -euo pipefail
[[ $EUID == 0 ]] || exit 2
systemctl disable --now jrm-native-worker
unlink /etc/systemd/system/jrm-native-worker.service
systemctl daemon-reload
echo 'Native Worker service removed. Configuration, venv and task data are available for reinstall.'
