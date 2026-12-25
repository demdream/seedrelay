#!/bin/bash
set -euo pipefail
umask 007
Q="${PIM_QUEUE:-/pim-queue}/events"
[ -d "$Q" ] || { echo 'PIM_QUEUE_MOUNT_REQUIRED' >&2; exit 1; }
if [ -n "${sonarr_eventtype:-}" ]; then APP=sonarr; EVENT="$sonarr_eventtype"; KEYS='sonarr_eventtype sonarr_series_id sonarr_series_title sonarr_episodefile_id sonarr_episodefile_path sonarr_episodefile_sourcepath sonarr_episodefile_episodeids sonarr_download_id sonarr_isupgrade'
else APP=radarr; EVENT="${radarr_eventtype:-Unknown}"; KEYS='radarr_eventtype radarr_movie_id radarr_movie_title radarr_moviefile_id radarr_moviefile_path radarr_moviefile_sourcepath radarr_download_id radarr_isupgrade'; fi
case "$EVENT" in Test) exit 0;; Download|Upgrade) ;; *) exit 0;; esac
TMP="$(mktemp "$Q/.import.XXXXXXXX")"
trap 'rm -f "$TMP"' EXIT
for KEY in $KEYS; do
 VALUE="${!KEY:-}"
 [[ "$VALUE" != *$'\n'* && "$VALUE" != *$'\r'* ]] || { echo 'INVALID_EVENT_FIELD' >&2; exit 1; }
 printf '%s=%s\n' "$KEY" "$VALUE"
done | LC_ALL=C sort > "$TMP"
HASH="$(sha256sum "$TMP")"; HASH="${HASH%% *}"
sync -f "$TMP"
FINAL="$Q/$APP-$HASH.import"
if ! ln "$TMP" "$FINAL" 2>/dev/null; then
 [ -f "$FINAL" ] && [ ! -L "$FINAL" ] && cmp -s "$TMP" "$FINAL" || exit 1
fi
rm "$TMP"
sync -f "$Q"
trap - EXIT
