#!/usr/bin/env bash
set -euo pipefail

case "${1-}" in
  query|person|project|waiting) ;;
  *) printf "%s\n" "Usage: lookup.sh query|person|project|waiting [arguments]" >&2; exit 2 ;;
esac
for argument in "$@"; do
  case "$argument" in
    --root|--root=*|--index|--index=*|--include-root|--include-root=*|--)
      printf "%s\n" "This wrapper uses the main archive index; root/index overrides are not allowed." >&2
      exit 2 ;;
  esac
done

script=$(realpath -- "${BASH_SOURCE[0]}")
checkout=$(realpath -- "$(dirname -- "$script")/../../..")
# The main archive lives outside the checkout; older setups kept it inside.
archive="$HOME/.local/share/recall/archive"
[ -d "$archive/data" ] || archive=$checkout
# The dev shell runs checkout source relative to the working directory.
cd -- "$checkout"
if [ "$1" = waiting ]; then
  # Reads the replays beside the archive and asks notmuch about email.
  exec nix develop --offline "$checkout" -c recall "$@" --root "$archive"
fi
exec nix develop --offline "$checkout" -c recall search "$@" --root "$archive"
