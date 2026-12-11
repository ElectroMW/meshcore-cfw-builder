#!/usr/bin/env bash
set -euo pipefail

exec 9>/run/lock/meshcore-flasher.lock
flock -n 9 || exit 0
status=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' meshcore-builder)
if [[ "$status" == unhealthy ]]; then
    docker restart -t 10 meshcore-builder
fi
