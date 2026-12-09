# Recall

Recall is a local-first personal archive. It collects messages, email and calendar
entries so I can search past events and turn saved evidence into readable daily
journals.

Raw evidence and daily normalized events are the archive. Journals, timelines
and the search index are derived views, not substitutes for that evidence.
Capture first, interpret later.

## What works

| Source | Available input |
| --- | --- |
| Slack | Daily or incremental API capture; bounded date-range backfill |
| Telegram | TDLib capture and daemon; offline pending-queue drain; Desktop collection exports |
| BlueBubbles | Webhooks; bounded REST outage recovery; Messages history export/import |
| Google Messages | RCS and SMS from a local [gmcli](https://github.com/fdsouvenir/gmcli) archive (`recall capture gmessages`) |
| Email | Local notmuch queries |
| Calendar | Local khal queries |
| Contacts | Local vCards (vdirsyncer) name people across sources |

Recall also has cross-source identity resolution, source-native attachment
metadata and optional byte downloads, isolated replay, SQLite full-text search,
and cited Org journal generation through Pi.

There is no web UI. The nightly loop is available as `recall-nightly`; scheduling
needs host configuration. Worklogs, broader remote backfill and fuzzy cross-source
deduplication are not implemented. Capture and real-world media coverage still
need validation. A passing hash or citation
check does not prove complete history or a journal's factual claims.

## Get started

Requires Python 3.12 or newer. From this checkout, Nix supplies Python, CLI
dependencies, notmuch, khal and TDLib:

```bash
nix develop
recall init
recall --help
```

Without Nix, install the Python package in a virtual environment. Install
notmuch, khal or TDLib separately if using those connectors:

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
recall init
```

Commands use `--root`, then `RECALL_ROOT`, then the current directory as their
workspace. The Nix shell defaults `RECALL_ROOT` to
`$XDG_DATA_HOME/recall/archive` and runs `recall` from this checkout's source.
Use explicit roots when working with another archive.

Copy the needed [source config examples](config/sources/) to `.toml` files in
that workspace and set their credential environment variables, either exported
or in the workspace's own owner-only `.env`. Keep
`artifact_download_policy = "metadata-only"` unless byte acquisition is intended.
For BlueBubbles, replace the example token and LAN settings before serving.
See [source setup](docs/usage.md#source-setup).

## Search saved history

Search needs normalized events and a built index. Indexing is explicit; queries
never fetch remote data:

```bash
recall search index --root /path/to/archive
recall search query "school" --root /path/to/archive --from 2026-03-27 --to 2026-04-02
recall search person "Alex" --root /path/to/archive --json
recall search project "Client project" --root /path/to/archive --org
recall search status --root /path/to/archive --json
```

Results cite saved evidence. Person lookup keeps ambiguous identities separate.
The index is a snapshot; inspect its date bounds and freshness before treating
an empty result as meaningful. See [search and recall](docs/usage.md#search-and-recall).

## See what is waiting on you

`recall waiting` lists conversations where someone else spoke last and you have
not answered, across Slack, Telegram, iMessage, Google Messages and email:

```bash
recall waiting --root /path/to/archive            # last 7 days, text
recall waiting --root /path/to/archive --days 2 --json
recall waiting --root /path/to/archive --source slack --source telegram
```

One-to-one chats count whenever the other person spoke last. Group chats count
only when you were mentioned or replied to, or someone answered a Slack thread
you posted in. Writing, a tapback or a reaction counts as answering; bots, short
codes and toll-free numbers never wait on you. Chats come from the replays beside
the archive (or `--include-root`). Email is asked of notmuch at run time: inbox mail
to you, not tagged `replied`, from someone you have written to, and not a mailing
list. Recall keeps no read state, so this is unanswered rather than unread.
Whether a last message needs an answer is left to the reader: `--json` includes each
conversation's last few messages, yours included, for an agent to judge.
[`examples/refresh.sh`](examples/refresh.sh), packaged as `recall-refresh`, keeps
chats current between nightly runs; see [the nightly loop](#nightly-loop).

## Rebuild without changing the archive

Replay saved captures into a separate workspace. Email and calendar, when
selected, query their local stores. This command does not pull remote history:

```bash
recall rebuild --root /path/to/archive --output-root /path/to/replay \
  --from 2026-03-27 --to 2026-04-02 --timezone America/Edmonton \
  --source slack --source bluebubbles --source telegram
```

Input and output roots must not overlap. Missing and failed sources remain
visible in coverage records. Review the replay before including it in an index
or journal. See [replay and backfill](docs/usage.md#replay-and-backfill).

## Make a journal preview

Journal generation uses the Pi SDK with a fixed single-request policy. Configure
`RECALL_NODE_EXECUTABLE` and `RECALL_PI_SDK` with absolute Node executable and SDK
entry-module paths, or pass `--node-executable` and `--pi-sdk`. Both generation
commands enforce an input byte budget. No alternate CLI runner exists.
It sends evidence to the selected provider, so approve transmission before running:

```bash
recall journal build --root /path/to/replay \
  --from 2026-03-27 --to 2026-04-02 --timezone America/Edmonton \
  --author "Your name" --output /path/to/preview
```

`--select default` on `journal input-view` or `journal build` chooses a bounded
day without hand-picking events. It drops credential-like text, bulk and
automated mail, then the largest emails, and lists every omission with its reason.

The runner saves immutable cited revisions, resumes unchanged days and refuses
to overwrite edited entries. Review claims and omissions before using
`recall journal publish`. Preparation, inspection and publication need no model
request. See [journals](docs/usage.md#journals).

## Nightly loop

[`examples/nightly.sh`](examples/nightly.sh), packaged as `recall-nightly`, runs end to end:

1. Capture new Slack messages.
2. Replay local mail, calendar, Slack, any BlueBubbles spool and any Telegram
   capture from the oldest journal day through today.
3. Rebuild search over the archive and every `replays/*` root.
4. Write a journal entry from mail, calendar, Slack, iMessage, Telegram and Google Messages, with
   `--select default`, for each of the last seven days
   (`RECALL_CATCHUP_DAYS`) that has none yet. A missed or failed night heals on the
   next run. `recall-nightly DAY...` journals exactly those days instead.

It expects the layout under `$XDG_DATA_HOME/recall`: `archive/`, an optional
`bluebubbles/` receiver root, and `replays/`. Each run appends one line to
`nightly.log` there, so its result survives a reboot even when the system journal
does not. The [service and timer examples](examples/systemd/) need the author name
and runner paths reviewed per host. When `PI_CODING_AGENT_DIR` is unset and June is
installed, the loop uses the Pi login `june accounts pick pi` chooses.

Entries go straight to `~/org/journal` (`RECALL_JOURNAL_OUTPUT`). Edit any entry
when you like; Recall refuses to overwrite an edited entry. If Slack capture or one
day's journal fails, or a BlueBubbles or Telegram replay or the search index fails,
the loop still finishes the rest, then exits with failure so systemd can send an alert.
Only a failed local replay stops it early, since journals depend on it.

`recall-refresh` is the quick half for `recall waiting`, meant for a timer every
15 minutes: it fetches new Slack and Google Messages and rebuilds yesterday and
today for the four chat sources, with no index, journal or model call. It shares
`update.lock` under the Recall home with the nightly, so a refresh skips while the
nightly runs and the nightly waits for a refresh to finish.

## Storage and development

Each workspace keeps raw captures in `data/raw/`, daily event JSONL in
`data/normalized/YYYY/`, attachment metadata and bytes in `data/artifacts/`,
derived views in `data/derived/`, and SQLite identities/cursors in
`data/state/recall.sqlite3`. Local Maildir and calendars remain authoritative.
Back up raw evidence, acquired bytes, state and accepted replay workspaces
alongside journals. Git ignores private data and config; that is not a backup.
Keep the real archive outside the checkout, where `git clean` cannot reach it.
On kit it belongs in `~/.local/share/recall/archive`. Schema changes to an
existing database need `recall migrate`, which backs it up first.

Source lives in `src/recall/`; fixtures and regressions live in `tests/`.
Check this checkout explicitly rather than assuming the packaged CLI matches:

```bash
PYTHONPATH="$PWD/src" python -m recall.cli.main --help
pytest -q
ruff check src tests
ruff format --check src tests
```

`nix build --no-link` builds the standalone CLI package. Use `git+file:///path/to/recall`
for local flake overrides. A `path:` input copies ignored files, including `.env`,
into the world-readable Nix store. Deployment examples in [examples/systemd/](examples/systemd/)
need host-specific paths, persistence and credentials checked before use.

Detailed commands and safety limits live in the [usage guide](docs/usage.md).
Project contracts, working rules, TODOs and validation progress live outside
this repository in `~/org/work/suderman/recall/recall.org` and its linked
`contracts.org`.
