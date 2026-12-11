#!/usr/bin/env bash
set -euo pipefail

exec 9>/run/lock/meshcore-flasher.lock
flock -n 9 || exit 0

repository=ElectroMW/meshcore-cfw-builder
source_dir=/opt/meshcore-flasher/source
releases=/opt/meshcore-flasher/releases
mkdir -p "$releases"
if [[ ! -d "$source_dir/.git" ]]; then
    git clone --no-checkout "https://github.com/$repository.git" "$source_dir"
fi
git -C "$source_dir" fetch -q origin refs/heads/main
revision=$(git -C "$source_dir" rev-parse FETCH_HEAD)
previous=$(docker inspect -f '{{.Config.Image}}' meshcore-builder 2>/dev/null || true)
candidate="cfw-builder:$revision"
[[ "$previous" != "$candidate" ]] || exit 0

tested_revision=$(curl -fsS --max-time 15 \
    "https://api.github.com/repos/$repository/actions/workflows/tests.yml/runs?branch=main&event=push&status=success&per_page=1" |
    python3 -c 'import json, sys; runs = json.load(sys.stdin)["workflow_runs"]; print(runs[0]["head_sha"] if runs else "")')
[[ "$tested_revision" == "$revision" ]] || exit 0

release="$releases/$revision"
mkdir -p "$release"
git -C "$source_dir" archive "$revision" | tar -x -C "$release"
cd "$release"
compose=(docker compose -p meshcore-cfw-builder -f docker-compose.yml -f deploy/compose.production.yml)
MESHCORE_IMAGE="$candidate" "${compose[@]}" build firmware-builder
if MESHCORE_IMAGE="$candidate" "${compose[@]}" up -d --no-build --wait --wait-timeout 95 firmware-builder; then
    echo "Deployed $revision"
else
    if [[ -n "$previous" ]]; then
        MESHCORE_IMAGE="$previous" "${compose[@]}" up -d --no-build --wait --wait-timeout 95 firmware-builder
    fi
    exit 1
fi
