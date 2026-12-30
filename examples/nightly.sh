#!/usr/bin/env bash
# Nightly Recall loop: capture, replay, index, then write every missing journal day.
#
# Layout under RECALL_HOME (default $XDG_DATA_HOME/recall):
#   archive/          main archive: raw captures, identities, source config
#   bluebubbles/      optional BlueBubbles receiver root (capture spool)
#   gmessages/        optional gmcli store (GMCLI_STORE) for Google Messages
#   replays/<name>/   rebuilt normalized days; every one is indexed
#   nightly.log       one line per run, kept across reboots
#
# Photos are optional and never fail the run; nightly.log says how they went. An
# IMMICH_API_KEY in archive/.env adds your own library, and RECALL_VISION_URL there
# adds descriptions and the photos in BlueBubbles and Telegram messages.
#
# With no arguments it journals each of the last RECALL_CATCHUP_DAYS days (default 7)
# that has no entry yet, so a missed or failed night heals on the next run. Pass
# YYYY-MM-DD arguments to journal exactly those days instead.
#
# Journal generation sends the selected evidence to the configured model. The
# runner needs RECALL_NODE_EXECUTABLE and RECALL_PI_SDK, and a Pi agent directory
# with credentials. When PI_CODING_AGENT_DIR is unset and June is installed, each
# day uses the Pi login June picks then, and a failed day retries once on another
# login, so one account reaching its usage limit does not stop the rest.
set -euo pipefail

home=${RECALL_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/recall}
archive=$home/archive
tz=${RECALL_TIMEZONE:-America/Edmonton}
author=${RECALL_AUTHOR:?Set RECALL_AUTHOR to the journal author name}
# The real journal. Entries are written once; edited entries are never overwritten.
output=${RECALL_JOURNAL_OUTPUT:-$HOME/org/journal}
catchup=${RECALL_CATCHUP_DAYS:-7}
today=$(TZ=$tz date +%F)

days=()
if (($#)); then
  days=("$@")
else
  for ((i = catchup; i >= 1; i--)); do
    day=$(TZ=$tz date -d "$today -$i day" +%F)
    [[ -e $output/${day:0:4}/${day:5:2}/$day.org ]] || days+=("$day")
  done
fi

status=0
photos=off
mkdir -p "$home"
# recall-refresh shares this lock; wait for a running refresh rather than overlap it.
exec 9>"$home/update.lock"
flock 9
# shellcheck disable=SC2329  # Invoked by the EXIT trap, including on early failure.
log_run() {
  local rc=$?
  printf "%s exit=%s days=%s photos=%s\n" "$(date -Is)" "$rc" "${days[*]:--}" "$photos" >>"$home/nightly.log"
}
trap log_run EXIT

june_pick=0
[[ -z ${PI_CODING_AGENT_DIR-} ]] && command -v june >/dev/null && june_pick=1
# Point Pi at the login June ranks best now; fail when it cannot or picks the same one.
pick_pi() {
  local slot
  ((june_pick)) && slot=$(june accounts pick pi 2>/dev/null) && [[ -n $slot ]] || return 1
  [[ ${PI_CODING_AGENT_DIR-} != "$HOME/.local/state/june/accounts/$slot" ]] || return 1
  export PI_CODING_AGENT_DIR=$HOME/.local/state/june/accounts/$slot
}

# Continue from saved evidence after a capture failure, but fail the service
# at the end so its failure alert still reaches the author.
if [[ -f $archive/config/sources/slack.toml ]]; then
  if ! recall capture slack --root "$archive" --incremental; then
    status=1
    echo "recall-nightly: Slack capture failed; continuing with saved evidence" >&2
  fi
fi

# Google Messages: gmcli keeps the phone pairing and its own archive; copy what changed.
gmcli_store=${GMCLI_STORE:-$home/gmessages}
if [[ -f $gmcli_store/gmcli.db ]]; then
  if ! recall capture gmessages --root "$archive" --store "$gmcli_store"; then
    status=1
    echo "recall-nightly: Google Messages capture failed; continuing with saved evidence" >&2
  fi
fi

# Name people from the local address book (vdirsyncer's CardDAV copy) for search
# and journals. A failure keeps yesterday's names.
contacts=${RECALL_CONTACTS_DIR:-$HOME/.local/share/contacts}
if [[ -d $contacts ]]; then
  if ! recall entities sync contacts --root "$archive" --dir "$contacts"; then
    status=1
    echo "recall-nightly: contacts sync failed; keeping saved names" >&2
  fi
fi

# Replay from the oldest journal day through today so late arrivals are included.
# Journals need the local replay; the other steps only warn and fail the run at the end.
first=${days[0]:-$today}
for day in "${days[@]}"; do
  if [[ $day < $first ]]; then first=$day; fi
done
recall rebuild --root "$archive" --output-root "$home/replays/local" \
  --from "$first" --to "$today" --timezone "$tz" \
  --source email --source calendar --source slack
journal_roots=()
if [[ -d $home/bluebubbles/data ]]; then
  if ! recall rebuild --root "$home/bluebubbles" --output-root "$home/replays/bluebubbles" \
    --from "$first" --to "$today" --timezone "$tz" --source bluebubbles; then
    status=1
    echo "recall-nightly: BlueBubbles replay failed; using the saved replay" >&2
  fi
  journal_roots+=(--include-root "$home/replays/bluebubbles")
fi
if [[ -f $archive/config/sources/telegram.toml ]]; then
  if ! recall rebuild --root "$archive" --output-root "$home/replays/telegram" \
    --from "$first" --to "$today" --timezone "$tz" --source telegram; then
    status=1
    echo "recall-nightly: Telegram replay failed; using the saved replay" >&2
  fi
  journal_roots+=(--include-root "$home/replays/telegram")
fi

if [[ -d $archive/data/raw/gmessages ]]; then
  if ! recall rebuild --root "$archive" --output-root "$home/replays/gmessages" \
    --from "$first" --to "$today" --timezone "$tz" --source gmessages; then
    status=1
    echo "recall-nightly: Google Messages replay failed; using the saved replay" >&2
  fi
  journal_roots+=(--include-root "$home/replays/gmessages")
fi

# Photos: look back a week, since a phone can upload late. A failure is retried the
# next night from the saved evidence, so it warns without failing the run.
configured() { [[ -f $archive/.env ]] && grep -Eq "^(export )?$1=.+" "$archive/.env"; }
photo_first=$(TZ=$tz date -d "$today -$catchup day" +%F)
photo_sources=()
photo_failed() {
  photos=failed
  echo "recall-nightly: $1 failed; continuing without new photos from it" >&2
}
if configured IMMICH_API_KEY; then
  photos=ok
  photo_sources+=(--source immich)
  recall capture immich --root "$archive" --from "$photo_first" --to "$today" \
    --timezone "$tz" || photo_failed "Immich capture"
fi
# Learn who is named in the library, to know their faces in messages. Yesterday's will do.
if configured IMMICH_API_KEY && configured RECALL_FACES_URL; then
  recall faces index --root "$archive" || photo_failed "face index"
fi
if configured RECALL_VISION_URL && [[ -d $home/replays/bluebubbles/data ]]; then
  [[ $photos == failed ]] || photos=ok
  photo_sources+=(--source message-photo)
  telegram_photos=()
  [[ ! -d $home/replays/telegram/data ]] ||
    telegram_photos=(--telegram "$home/replays/telegram")
  recall capture message-photos --root "$archive" --messages "$home/replays/bluebubbles" \
    "${telegram_photos[@]}" \
    --bluebubbles-root "$home/bluebubbles" --from "$photo_first" --to "$today" ||
    photo_failed "message photo capture"
fi
if ((${#photo_sources[@]})); then
  recall rebuild --root "$archive" --output-root "$home/replays/photos" \
    --from "$photo_first" --to "$today" --timezone "$tz" "${photo_sources[@]}" ||
    photo_failed "photo replay"
fi
[[ ! -d $home/replays/photos/data/normalized ]] ||
  journal_roots+=(--include-root "$home/replays/photos")

# Later include roots win identical event IDs; order by name for stability.
index_roots=()
for replay in "$home"/replays/*/; do
  index_roots+=(--include-root "${replay%/}")
done
if ! recall search index --root "$archive" "${index_roots[@]}"; then
  status=1
  echo "recall-nightly: search index failed; the previous index stays" >&2
fi

# One day per build, so one bad day does not block the others.
journal() {
  recall journal build --root "$home/replays/local" "${journal_roots[@]}" \
    --people-root "$archive" --from "$1" --to "$1" --timezone "$tz" \
    --author "$author" --select default --output "$output"
}
for day in "${days[@]}"; do
  pick_pi || true
  journal "$day" && continue
  if pick_pi; then
    echo "recall-nightly: journal for $day failed; retrying on another Pi login" >&2
    journal "$day" && continue
  fi
  status=1
  echo "recall-nightly: journal for $day failed" >&2
done

exit "$status"
