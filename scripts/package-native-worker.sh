#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
out=${1:-jrm-native-worker-1.5.0.tar.gz}
tar -czf "$out" jrmshare/*.py requirements.txt deploy/native/jrm-native-worker.service \
  scripts/install-native-worker.sh scripts/update-native-worker.sh scripts/uninstall-native-worker.sh \
  scripts/native-venv.sh docs/native-worker.md
