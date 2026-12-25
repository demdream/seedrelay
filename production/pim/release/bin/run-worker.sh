#!/bin/bash
set -euo pipefail
: "${PIM_HOME:?Set PIM_HOME to the physical persistent directory}"
PACKAGE="$(cd "$(dirname "$0")/.." && pwd -P)"
QUEUE="${PIM_V34_QUEUE:-$PIM_HOME/queue-v34}"
[ -f "$PIM_HOME/ENABLED-V34" ] || exit 0
[ ! -f "$PIM_HOME/ENABLED" ] || { echo 'LEGACY_PIM_STILL_ENABLED' >&2; exit 1; }
[ ! -f "$PIM_HOME/cleaner/AUTO_ENABLED" ] || { echo 'LEGACY_CLEANER_STILL_ENABLED' >&2; exit 1; }
exec 9>/run/post-import-migrator-v3.lock
flock -n 9 || { echo 'PIM_LOCK_BUSY' >&2; exit 1; }
python3 "$PACKAGE/tools/release.py" verify "$PACKAGE"
python3 "$PACKAGE/tools/release.py" gate "$PIM_HOME" "$QUEUE"
# shellcheck source=/dev/null
source "$PIM_HOME/config/runtime-mounts.sh"
: "${PIM_IMAGE:?Configure the pinned Node 20 image}"
exec docker run --rm --name post-import-migrator-worker --init --read-only --network bridge --cap-drop ALL --security-opt no-new-privileges --user 99:100 --pids-limit 96 --memory 384m --cpus 1 --stop-timeout 900 \
 "${PIM_RUNTIME_ARGS[@]}" -e PIM_QUEUE=/queue -e PIM_PIN_CONFIG=/pim-config/pins.json \
 --mount "type=bind,src=$PACKAGE,dst=/engine,readonly" \
 --mount "type=bind,src=$PACKAGE/shared,dst=/shared,readonly" \
 --mount "type=bind,src=$PACKAGE/tools,dst=/pim-tools,readonly" \
 --mount "type=bind,src=$PIM_HOME/config,dst=/pim-config,readonly" \
 --mount "type=bind,src=$QUEUE,dst=/queue" \
 --mount "type=bind,src=$PIM_HOME/runtime/radarr,dst=/pim-state/radarr" \
 --mount "type=bind,src=$PIM_HOME/runtime/sonarr,dst=/pim-state/sonarr" \
 --entrypoint node "$PIM_IMAGE" /engine/worker/main.js
