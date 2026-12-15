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
archive="$HOME/.local/share/recall/archive"
if [ ! -d "$archive/data" ]; then
  # The archive lives on one host (RECALL_HOST, default bot); run this same script
  # there, from the checkout at the same place under the home directory.
  if [ -n "${RECALL_ON_HOST-}" ]; then
    printf "%s\n" "No Recall archive at $archive on $(hostname -s)." >&2
    exit 1
  fi
  remote=$(printf "%q " "${checkout#"$HOME"/}/skills/recall-history/scripts/lookup.sh" "$@")
  exec ssh -o BatchMode=yes "${RECALL_HOST:-bot}" "RECALL_ON_HOST=1 bash $remote"
fi
if [ "$1" != waiting ]; then
  set -- search "$@"
fi
# Prefer the installed package, the version that captures and indexes the archive.
# Nothing roots the dev shell, so garbage collection can delete it.
if command -v recall >/dev/null; then
  exec recall "$@" --root "$archive"
fi
# The dev shell runs checkout source relative to the working directory.
cd -- "$checkout"
exec nix develop --offline "$checkout" -c recall "$@" --root "$archive"
