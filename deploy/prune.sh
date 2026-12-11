#!/usr/bin/env bash
set -euo pipefail

exec 9>/run/lock/meshcore-flasher.lock
flock -n 9 || exit 0

lock=/opt/meshcore-flasher/state/builds.lock
if [[ ! -f "$lock" ]]; then
    echo "Build lock is not available. Skipping cleanup."
    exit 0
fi

if [[ $(docker inspect -f '{{if .State.Running}}{{index .Config.Labels "uk.thebuzzard.meshcore.build-lock"}}{{end}}' meshcore-builder) != 1 ]]; then
    echo "Build-aware container is unavailable. Skipping cleanup."
    exit 0
fi

exec 8<"$lock"
if ! flock -n 8; then
    echo "Firmware builds are queued or running. Skipping cleanup."
    exit 0
fi

docker exec meshcore-builder pio system prune --cache --force
