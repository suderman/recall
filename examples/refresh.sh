#!/usr/bin/env bash
# Quick Recall refresh for `recall waiting`: fetch new Slack and Google Messages,
# then rebuild today's and yesterday's chat replays. Telegram and BlueBubbles
# already arrive live. No search index, journal or model call; the nightly does those.
#
# Uses the nightly's layout under RECALL_HOME and its lock, so the two never overlap:
# a refresh that finds the nightly running skips, and the nightly waits for a refresh.
set -euo pipefail

home=${RECALL_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/recall}
archive=$home/archive
tz=${RECALL_TIMEZONE:-America/Edmonton}
today=$(TZ=$tz date +%F)
yesterday=$(TZ=$tz date -d "$today -1 day" +%F)

mkdir -p "$home"
exec 9>"$home/update.lock"
if ! flock -n 9; then
  echo "recall-refresh: an update is already running; skipping" >&2
  exit 0
fi

status=0
warn() {
  status=1
  echo "recall-refresh: $*" >&2
}
replay() {
  recall rebuild --root "$1" --output-root "$home/replays/$2" \
    --from "$yesterday" --to "$today" --timezone "$tz" --source "$3" >/dev/null
}

if [[ -f $archive/config/sources/slack.toml ]]; then
  recall capture slack --root "$archive" --incremental >/dev/null || warn "Slack capture failed"
  # Slack shares the local replay with email and calendar; rebuild replaces only Slack.
  replay "$archive" local slack || warn "Slack replay failed"
fi
gmcli_store=${GMCLI_STORE:-$home/gmessages}
if [[ -f $gmcli_store/gmcli.db ]]; then
  recall capture gmessages --root "$archive" --store "$gmcli_store" >/dev/null ||
    warn "Google Messages capture failed"
  replay "$archive" gmessages gmessages || warn "Google Messages replay failed"
fi
if [[ -f $archive/config/sources/telegram.toml ]]; then
  replay "$archive" telegram telegram || warn "Telegram replay failed"
fi
if [[ -d $home/bluebubbles/data ]]; then
  replay "$home/bluebubbles" bluebubbles bluebubbles || warn "BlueBubbles replay failed"
fi
exit "$status"
