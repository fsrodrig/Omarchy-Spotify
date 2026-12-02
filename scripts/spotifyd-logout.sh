#!/usr/bin/env bash
set -euo pipefail

source_root=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
state_root=${XDG_STATE_HOME:-"$HOME/.local/state"}
cache_root=${XDG_CACHE_HOME:-"$HOME/.cache"}
runtime_dir=${OMARCHY_SPOTIFY_RUNTIME_DIR:-"$HOME/.local/lib/omarchy-spotify"}

[[ $state_root == /* && $state_root != / && $cache_root == /* && $cache_root != / ]] || {
  echo "spotifyd-logout.sh: refusing an unsafe credential path" >&2
  exit 3
}

credential_files=(
  "$state_root/omarchy-spotify/oauth/credentials.json"
  "$state_root/omarchy-spotify/zeroconf/credentials.json"
  "$cache_root/spotifyd/oauth/credentials.json"
  "$cache_root/spotifyd/zeroconf/credentials.json"
)
[[ ${credential_files[0]} == "$state_root/omarchy-spotify/oauth/credentials.json" ]] || exit 3
[[ ${credential_files[2]} == "$cache_root/spotifyd/oauth/credentials.json" ]] || exit 3

"$source_root/scripts/playback-runtime.sh" stop
if [[ $("$source_root/scripts/playback-runtime.sh" unit) == omarchy-spotify.service ]]; then
  exec "$runtime_dir/omarchy-spotify-backend" clear-credentials
fi
rm -f -- "${credential_files[@]}"
