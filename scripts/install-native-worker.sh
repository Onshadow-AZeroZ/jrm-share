#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: sudo $0 USER [DATA_DIR [IPC_DIR [JASNA_BIN [JASNA_CONFIG_DIR]]]]" >&2
  exit 2
}
[[ $EUID == 0 && $# -ge 1 && $# -le 5 ]] || usage
source_dir=$(cd "$(dirname "$0")/.." && pwd)
worker_user=$1
[[ $worker_user =~ ^[a-z_][a-z0-9_-]*\$?$ ]] || usage
worker_uid=$(id -u "$worker_user")
[[ $worker_uid != 0 ]] || { echo 'Use a non-root worker account.' >&2; exit 1; }
worker_home=$(getent passwd "$worker_user" | cut -d: -f6)
data_dir=${2:-/srv/jrm-share/data}
ipc_dir=${3:-/srv/jrm-share/runtime}
binary=${4:-$worker_home/jasna/jasna}
config=${5:-$worker_home/jasna-config}
for path in "$worker_home" "$data_dir" "$ipc_dir" "$binary" "$config"; do
  [[ $path =~ ^/[a-zA-Z0-9_./-]+$ && $path != / ]] || { echo "Unsupported path: $path" >&2; exit 1; }
done
data_dir=$(realpath -m "$data_dir")
ipc_dir=$(realpath -m "$ipc_dir")
[[ $data_dir != / && $ipc_dir != / && $data_dir != "$ipc_dir" && $ipc_dir/ != "$data_dir/"* ]] || usage
runner=/opt/jrm-native-worker
check="--version"
runuser -u "$worker_user" -- test -x "$binary"
runuser -u "$worker_user" -- test -r "$config"
runuser -u "$worker_user" -- test -x "$config"
runuser -u "$worker_user" -- env XDG_CONFIG_HOME="$config" "$binary" "$check"
runuser -u "$worker_user" -- nvidia-smi -L
command -v ffmpeg >/dev/null
command -v ffprobe >/dev/null
if group_entry=$(getent group 10001); then
  [[ ${group_entry%%:*} == jrmshare-worker ]] || {
    echo 'GID 10001 is already used by another group. Reserve it for JRM Share before installing.' >&2
    exit 1
  }
else
  groupadd --gid 10001 jrmshare-worker
fi
install -d -m 0755 "$data_dir"
for path in "$data_dir/work" "$data_dir/work/.execution-logs" "$ipc_dir"; do
  [[ ! -L "$path" ]] || { echo "Rejecting symlink: $path" >&2; exit 1; }
  install -d -o 10001 -g 10001 -m 2770 "$path"
done
# Preserve existing input and results when switching worker mode.
find "$data_dir/work" -mindepth 1 -maxdepth 1 -type d -regextype posix-extended -regex '.*/[0-9a-f]{32}' \
  -exec chgrp 10001 {} + -exec chmod 2770 {} +
find "$data_dir/work" -mindepth 2 -maxdepth 2 -type f -regextype posix-extended \
  -regex '.*/[0-9a-f]{32}/(input\.video|result\.(mp4|mkv|mov))' -exec chgrp 10001 {} + -exec chmod 0660 {} +
if [[ -f $data_dir/work/.gpu.lock && ! -L $data_dir/work/.gpu.lock ]]; then
  chgrp 10001 "$data_dir/work/.gpu.lock"
  chmod 0660 "$data_dir/work/.gpu.lock"
fi
runuser -u "$worker_user" -G jrmshare-worker -- test -w "$data_dir/work"
runuser -u "$worker_user" -G jrmshare-worker -- test -x "$ipc_dir"

install -d -m 0755 "$runner" "$runner/jrmshare" /etc/systemd/system/jrm-native-worker.service.d
if [[ ! -x $runner/venv/bin/python ]]; then
  python3 -m venv "$runner/venv"
fi
"$runner/venv/bin/python" -m pip install -r "$source_dir/requirements.txt"
# Stop the old runner only after the venv has been prepared.
if systemctl is-active --quiet jrm-native-worker; then
  systemctl stop jrm-native-worker
fi
install -m 0644 "$source_dir"/jrmshare/*.py "$runner/jrmshare/"
install -m 0644 "$source_dir/deploy/native/jrm-native-worker.service" /etc/systemd/system/
umask 077
cat > /etc/jrm-native-worker.env <<ENV
JRM_JASNA_BIN=$binary
XDG_CONFIG_HOME=$config
HOME=$worker_home
JRM_WORK=$data_dir/work
JRM_WORKER_SOCKET=$ipc_dir/worker.sock
ENV
cat > /etc/systemd/system/jrm-native-worker.service.d/identity.conf <<CONF
[Service]
User=$worker_user
SupplementaryGroups=jrmshare-worker
EnvironmentFile=-/etc/jrm-native-worker.local.env
CONF
systemctl daemon-reload
systemctl enable jrm-native-worker
if [[ -S $ipc_dir/worker.sock ]]; then
  runuser -u "$worker_user" -G jrmshare-worker -- env PYTHONPATH="$runner" \
    JRM_WORKER_SOCKET="$ipc_dir/worker.sock" "$runner/venv/bin/python" -m jrmshare.worker --check-ipc
else
  echo "Start the Server in native mode, then start jrm-native-worker."
fi
echo "Container configuration: JRM_NATIVE_UID=$worker_uid, IPC source=$ipc_dir"
