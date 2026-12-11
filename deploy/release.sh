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

# Check the actual run for this commit. Filtering by status on GitHub can lag
# behind the completed run and keep a tested revision from deploying.
curl -fsS --max-time 15 \
    "https://api.github.com/repos/$repository/actions/workflows/tests.yml/runs?head_sha=$revision" |
    python3 -c '
import json, sys
runs = json.load(sys.stdin)["workflow_runs"]
revision = sys.argv[1]
sys.exit(not any(
    run["head_sha"] == revision and run["head_branch"] == "main"
    and run["event"] == "push" and run["status"] == "completed"
    and run["conclusion"] == "success" for run in runs
))
' "$revision" || exit 0

release="$releases/$revision"
mkdir -p "$release"
git -C "$source_dir" archive "$revision" | tar -x -C "$release"
cd "$release"
compose=(docker compose -p meshcore-cfw-builder -f docker-compose.yml -f deploy/compose.production.yml)
if ! docker image inspect "$candidate" >/dev/null 2>&1; then
    MESHCORE_IMAGE="$candidate" "${compose[@]}" build firmware-builder
fi

# Hold the exclusive lock from the final admission check through replacement.
state=/opt/meshcore-flasher/state
install -d -m 0755 "$state"
exec 8>>"$state/builds.lock"
if ! flock -n 8; then
    echo "Builds are queued or running. Deferring $revision."
    exit 0
fi

if [[ -n "$previous" ]] && [[ $(docker inspect -f '{{index .Config.Labels "uk.thebuzzard.meshcore.build-lock"}}' meshcore-builder) != 1 ]]; then
    # The one-time upgrade from the old image needs an admission barrier too.
    if [[ ${MESHCORE_BOOTSTRAP_BUILD_LOCK:-} != yes ]]; then
        echo "The running image predates the build lock. Legacy cutover is required."
        exit 0
    fi
    trap 'docker unpause meshcore-builder >/dev/null 2>&1 || true' EXIT
    docker pause meshcore-builder
    # The old app has two baseline threads: the server and variant refresher.
    # Every accepted request and every active or queued build has its own thread.
    threads=$(docker top meshcore-builder -eLf | awk 'END {print NR-1}')
    if [[ "$threads" != 2 ]]; then
        echo "The legacy container has active work. Deferring cutover."
        exit 0
    fi
    docker kill meshcore-builder
    trap - EXIT
fi
if MESHCORE_IMAGE="$candidate" "${compose[@]}" up -d --no-build --wait --wait-timeout 95 firmware-builder; then
    echo "Deployed $revision"
else
    if [[ -n "$previous" ]]; then
        MESHCORE_IMAGE="$previous" "${compose[@]}" up -d --no-build --wait --wait-timeout 95 firmware-builder
    fi
    exit 1
fi
