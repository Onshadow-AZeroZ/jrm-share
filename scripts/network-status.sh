#!/usr/bin/env bash
set -euo pipefail
container=${1:-jrm-server}
printf 'Host IPv4 forwarding: '
sysctl -n net.ipv4.ip_forward
printf 'Host default: '
sysctl -n net.ipv4.tcp_congestion_control
printf 'Host algorithms: '
sysctl -n net.ipv4.tcp_available_congestion_control
pid=$(docker inspect -f '{{.State.Pid}}' "$container")
if [[ $pid == 0 ]]; then echo 'Container is stopped' >&2; exit 1; fi
printf 'Container default: '
nsenter -t "$pid" -n sysctl -n net.ipv4.tcp_congestion_control
printf 'Live HTTPS TCP sockets (start a transfer first):\n'
nsenter -t "$pid" -n ss -tin state established '( sport = :8443 or sport = :443 )'
