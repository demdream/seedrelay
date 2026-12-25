#!/bin/bash
set -euo pipefail
: "${PIM_HOME:?Set physical PIM_HOME}"
PACKAGE="$(cd "$(dirname "$0")/.." && pwd -P)"
QUEUE="${PIM_V34_QUEUE:-$PIM_HOME/queue-v34}"
MODE="${1:?import or rollback}"
[[ "$MODE" = import || "$MODE" = rollback ]] || exit 2
if [ -f "$PIM_HOME/ENABLED" ] || [ -f "$PIM_HOME/ENABLED-V34" ]; then
  echo 'BOTH_VERSIONS_MUST_BE_PAUSED' >&2
  exit 1
fi
exec 9>/run/post-import-migrator-v3.lock
flock -n 9 || { echo 'WORKER_STILL_RUNNING' >&2; exit 1; }
python3 "$PACKAGE/tools/release.py" verify "$PACKAGE"
python3 "$PACKAGE/tools/release.py" gate "$PIM_HOME" "$QUEUE"
exec docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges --user 99:100 \
 -e PIM_TRANSITION_LOCKED=1 \
 --mount "type=bind,src=$PACKAGE,dst=/engine,readonly" \
 --mount "type=bind,src=$PIM_HOME,dst=/home" \
 --mount "type=bind,src=$QUEUE,dst=/queue" \
 --mount "type=bind,src=${PIM_LEGACY_RADARR:?},dst=/legacy/radarr" \
 --mount "type=bind,src=${PIM_LEGACY_SONARR:?},dst=/legacy/sonarr" \
 --entrypoint node node:20.20.2-bookworm-slim@sha256:2cf067cfed83d5ea958367df9f966191a942351a2df77d6f0193e162b5febfc0 /engine/tools/transition.js "$MODE" /home /queue /legacy/radarr /legacy/sonarr
