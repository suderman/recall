# Using Recall

The [README](../README.md) covers the short path. This guide covers what runs on
its own, the commands worth knowing, and how each source is set up. Substitute
your own roots, dates and timezone.

Commands that take `--root` default to `RECALL_ROOT`, then the current
directory. Source settings live in `ROOT/config/sources/`, and credentials in
exported variables or the root's owner-only `.env`. Keep both private.

## Layout and services

Everything lives under `RECALL_HOME`, default `~/.local/share/recall`:

| Path | Holds |
| --- | --- |
| `archive/` | Raw Slack, Telegram and Google Messages captures, photo metadata, identities and search index |
| `bluebubbles/` | The iMessage receiver's own root |
| `replays/*` | Normalized days rebuilt from saved evidence, one root per source group |
| `nightly.log` | One line per nightly run: time, exit code, days journaled |
| `update.lock` | Shared by the nightly and the refresh so they never overlap |

On bot, the [NixOS module](https://github.com/suderman/nixos/blob/main/modules/home/default/options/recall.nix)
(`services.recall`) runs these user services:

| Unit | Does |
| --- | --- |
| `recall-nightly.timer` | 04:30: [`recall-nightly`](../examples/nightly.sh), the whole loop below |
| `recall-refresh.timer` | Every 15 minutes: [`recall-refresh`](../examples/refresh.sh), new Slack and Google Messages plus a two-day chat replay |
| `recall-telegram` | TDLib capture daemon, always on |
| `recall-gmessages` | `gmcli sync --follow`, keeping gmcli's archive current |
| `recall-bluebubbles`, `recall-bluebubbles-tunnel` | iMessage webhook receiver and its SSH tunnel to the BlueBubbles Mac |
| `recall-failure@` | Posts an ntfy alert when the nightly, Telegram or Google Messages unit fails |

The nightly:

1. Captures new Slack messages and copies new Google Messages rows.
2. Syncs names from the vCard address book (`RECALL_CONTACTS_DIR`, default
   `~/.local/share/contacts`).
3. Replays email, calendar and Slack into `replays/local`, and iMessage, Telegram
   and Google Messages into their own replays, from the oldest day it will journal
   through today.
4. Captures configured [photos](#photos) and rebuilds `replays/photos`.
5. Rebuilds search over the archive and every replay.
6. Writes missing entries for the previous seven days (`RECALL_CATCHUP_DAYS`)
   to `~/org/journal` (`RECALL_JOURNAL_OUTPUT`). `recall-nightly DAY...` journals
   only the listed days. Replay starts on the earliest of those dates.

A photo failure logs a warning. Other source, index or journal failures set the
exit status to 1 so the alert fires. Only a failed `replays/local` stops it early, because
journals need it. When `PI_CODING_AGENT_DIR` is unset and June is installed, each
day uses the Pi login `june accounts pick pi` chooses and retries once on another.

## Everyday commands

```bash
recall search query "school" --from 2026-03-27 --to 2026-04-02
recall search person "Alex" --json
recall search project "Client project" --org
recall search status --json
recall waiting --days 3
recall-nightly 2026-03-31        # run the loop, journaling just this day
tail nightly.log                 # in RECALL_HOME
```

### Search

`recall search index --root ARCHIVE --include-root REPLAY...` rebuilds the SQLite
FTS5 index from normalized events; the nightly does this. A failed index keeps the
old one. Later include roots win identical event IDs.

Queries match all words, newest first; `--relevance`, `--source`, `--from`,
`--to`, `--limit` and `--identity` narrow them. JSON gives each event with its
normalized and raw citations; `--org` quotes snippets and links to evidence. Each
result shows up to six people (sender first) by two labels each. Labels shared by
25 or more identities, such as "Email address", are kinds and are hidden.

`search person` lists identities resolved to a person of that name first, busiest
first, then identities that only carry the name as an observed label, and keeps
both apart from unlinked name mentions. `search project` never infers membership,
completion or hours. Both report the
indexed date range for each source. `search status` exits 1 when the index is
stale against its inputs. An empty result means "not in the index", not "never
happened".

If the archive moves, set `RECALL_RELOCATION_MAP` to a JSON list of `{"old": ...,
"new": ...}` absolute paths; the most specific match wins and nothing is
rewritten. Maildir flag renames resolve to the same message by filename and
Message-ID.

### Waiting on you

`recall waiting` reads the last `--days` (default 7) of normalized chat days and
asks notmuch about email, then lists each conversation whose latest message from
someone else came after your last message, tapback or reaction:

- One-to-one chats always count. Group chats count when a message names you or
  replies to one of yours (Slack `<@you>`, Telegram mentions and replies), or when
  someone answers a Slack thread you posted in.
- Slack bots, Telegram bots and channels, short codes and toll-free numbers never
  count.
- Email counts when it is in the inbox, addressed to you, not tagged `replied`, from
  an address you have written to, and has no `List-Unsubscribe`, `List-Id`, bulk
  `Precedence` or `Auto-Submitted` header. It is read live, not from Recall's copy.
- `--json` gives one record per conversation: source, sender, time, text, how many
  are unanswered and when the first arrived, citations or the email Message-ID, and
  `context`, the last `--context` messages (default 5) with yours included. Email
  context is each message's own text with the quoted thread cut off.

The rule is mechanical. Whether "Thanks!" needs an answer is left to the reader,
and the context is there for an agent to judge. Chats are as fresh as the last
refresh; a reply on another channel or in person is invisible. Without
`--include-root` it reads every replay beside the archive.

### Agents

The [recall-history skill](../skills/recall-history/SKILL.md) answers who, when and
what-happened questions, and what is waiting on you, through read-only `search` and
`waiting` calls. Link it into an agent's skill directory:

```bash
ln -s "$PWD/skills/recall-history" ~/.agents/skills/recall-history
```

Its wrapper runs the installed `recall`, or this checkout's dev shell where none
is installed, against the main archive and refuses capture, indexing and root
overrides. It is a guard rail, not a sandbox. On a host without the archive, it
runs the same script on `RECALL_HOST` (default `bot`) over SSH, from the
checkout at the same path under the home directory.

## Sources

### Slack

Copy [slack.toml.example](../config/sources/slack.toml.example) to
`config/sources/slack.toml` and set `SLACK_USER_TOKEN`. The token picks the
workspace; `account` only labels saved evidence.

```bash
recall capture slack --incremental
recall capture slack --date 2026-03-31
recall state show slack
```

Capture also records the people it sees. Incremental capture reads history from 14
days before its cursor so it can collect new replies in threads started earlier;
a reply to a thread whose first message is older than that is missed. History is
limited by what the token can read and by Slack retention. For a past range, backfill into a separate root and
replay it:

```bash
recall backfill slack --output-root /path/to/slack-raw \
  --from 2026-03-27 --to 2026-04-02 --timezone America/Edmonton --account work
recall rebuild --root /path/to/slack-raw --output-root /path/to/slack-replay \
  --from 2026-03-27 --to 2026-04-02 --timezone America/Edmonton --source slack
```

Each backfilled day is a hash-checked bundle; reruns reuse finished days. Replies
to threads started before the range may be missing.

### Telegram

Copy [telegram.toml.example](../config/sources/telegram.toml.example) to
`config/sources/telegram.toml`. Get `api_id` and `api_hash` from
[my.telegram.org](https://my.telegram.org) and set `TELEGRAM_API_ID`,
`TELEGRAM_API_HASH` and `TELEGRAM_PHONE_NUMBER`. The first login asks for the code
and any two-step password, or reads `TELEGRAM_AUTH_CODE` and
`TELEGRAM_AUTH_PASSWORD`. The Nix shell sets `TELEGRAM_TDLIB_LIBRARY_PATH`.

```bash
recall capture telegram tdlib-daemon --poll-seconds 30
recall state show telegram
```

Run one daemon per TDLib account. Updates go to a durable `pending.sqlite3` first
and are acknowledged only after the raw record and cursor are saved. If TDLib
cannot log in, `recall capture telegram drain --root COPY
--max-updates 1000` empties a copied queue into raw storage without network
access. Replay places late arrivals on their message day.

For older cloud chats, `recall capture telegram history --list-chats` lists
the chat IDs. Use `--chat-id` and `--before YYYY-MM-DD` to narrow the capture.
Set `--timezone` for the cutoff and `--output-root` for a separate history archive.

### iMessage (BlueBubbles)

Copy [bluebubbles.toml.example](../config/sources/bluebubbles.toml.example) to
`config/sources/bluebubbles.toml` in the receiver's root, bind it to
`127.0.0.1`, and replace the token with a private one.

```bash
recall capture bluebubbles serve --root ~/.local/share/recall/bluebubbles --skip-recovery
recall capture bluebubbles recover --root ~/.local/share/recall/bluebubbles
recall state show bluebubbles --root ~/.local/share/recall/bluebubbles --json
```

Register `/bluebubbles/webhook?token=...` on the BlueBubbles server at the
receiver's address (on bot, through the SSH tunnel to `bub`). Missed webhooks are
not fetched on their own. After an outage, run `recover` with `server_url` set and
`BLUEBUBBLES_PASSWORD` exported; it pulls the gap over REST and advances its
cursor only after every page succeeds.

Older history comes from the Mac's Messages database:

```bash
recall export bluebubbles-history /path/to/bundle \
  --from 2015-03-28 --to 2026-04-01 --include-attachment-bytes   # on the Mac
recall import bluebubbles-export /path/to/bundle --root ~/.local/share/recall/bluebubbles
```

### Google Messages

[gmcli](https://github.com/fdsouvenir/gmcli) pairs with the phone and keeps its own
SQLite archive. Pair once with `gmcli auth`; `recall-gmessages` keeps it syncing.
Recall copies the rows that changed, with no network access of its own:

```bash
recall capture gmessages --store ~/.local/share/recall/gmessages
```

Each run reads up to 50,000 messages. If it prints `has_more=yes`, run it
again to resume after the last message. Once caught up, Recall rereads the last
millisecond on the next run to catch late writes.

### Photos

Recall reads your own photos from Immich and the photos in BlueBubbles and Telegram messages.
The photo capture commands save metadata and descriptions only. Set these in
the root's `.env`:

- `IMMICH_URL` and `IMMICH_API_KEY`, for a key with `asset.read`, `asset.view` and
  `user.read`. Give it nothing more unless another app shares it: Recall only ever
  sends read requests, but a leaked key can do whatever it allows.
- `RECALL_VISION_URL`, an Ollama server that describes photos, such as
  `http://desktop:11434`. `RECALL_VISION_MODEL` defaults to
  `mistral-small3.2:24b`. Without it, library photos keep only time, place, camera,
  people, tags and description, and message photos are not read at all.

```bash
recall capture immich --root /path/to/root --from 2026-12-09 --to 2026-12-11
recall capture message-photos --root /path/to/root --from 2026-12-09 --to 2026-12-11 \
  --messages /path/to/replays/bluebubbles --bluebubbles-root /path/to/bluebubbles \
  --telegram /path/to/replays/telegram
recall rebuild --root /path/to/root --output-root /path/to/replays/photos \
  --from 2026-12-09 --to 2026-12-11 --timezone America/Edmonton \
  --source immich --source message-photo
```

Library capture keeps your own timeline photos and videos, at most 31 days, 2,000
assets and 10 minutes a run, on Immich 3.x and 4.x. Up to 40 photos a day are
described; videos are not. Message capture reads JPEG, PNG and WebP attachments up
to 25 MB, at most 200 images and 10 minutes a run. Both skip what they already have.

A message photo gets the names Immich has for the same photo in your own library: found
by its checksum or, since a phone can strip the location from a photo it shares, by the
second, camera and size it was taken with. One without names is looked up again on later
runs. Nothing is uploaded to Immich, so a photo that is not in your library has a
description and no names.

To name people in the photos others send, set `RECALL_FACES_URL` to the machine learning
server of your Immich, such as `http://photos:3003`; the Immich key then needs `face.read`
too. `recall faces index` learns some faces of each person you have named in your library,
nightly, and new photos are compared with them by Immich's own face model. A face gets a
name only when several known faces agree and nobody else comes close. The pictures go to
that server and nowhere else, and nothing in Immich changes. The index,
`data/derived/faces.json`, describes real faces: keep it as private as the photos.
`recall faces name PICTURE` prints who is in one as JSON.

Only the running Telegram capture may use its session, so with `RECALL_VISION_URL` set it
leaves each new photo in `data/spool/telegram-photos` (owner only), and message capture
deletes it once described, or after 7 days. Photos from channels, protected chats and
view-once messages are not kept.

Coordinates name the city from an offline GeoNames list (`RECALL_PLACES_DIR`, set by
the Nix package) and are never saved. Immich people become identities of their own,
never linked to Recall people unless you link them in `manual.toml`.

`recall-refresh` describes new message photos through the day. The nightly captures both from `RECALL_CATCHUP_DAYS` days ago through today
when configured in `archive/.env`. The journal model gets the times, cities,
names and descriptions, never a photo. A photo failure never fails the nightly;
`nightly.log` records `photos=ok`, `failed` or `off`.

### Email and calendar

Email is read from notmuch and calendar from khal at replay time; nothing is
copied in first. Calendar entries show plans, not attendance.

```bash
recall rebuild --output-root /path/to/replay --from 2026-03-31 --to 2026-03-31 \
  --timezone America/Edmonton --source email --source calendar
```

## Replay

`rebuild` turns saved evidence (and live email and calendar queries) into
normalized days in a separate output root:

```bash
recall rebuild --root /path/to/archive --output-root /path/to/replay \
  --from 2026-03-27 --to 2026-04-02 --timezone America/Edmonton \
  --source slack --source telegram --source bluebubbles --source gmessages \
  --source email --source calendar
```

Dates are local event days. Replay scans every capture date, so a late arrival
lands on the day it was sent. A source that succeeds replaces its own days;
missing or failed sources leave earlier output alone and show in coverage under
`data/state/rebuild/`. Repeat the command to resume. Input and output roots must
not overlap. When one event ID appears twice, the last observation in capture
order wins; the raw log keeps both.

## Journals

`journal build` sends one day's evidence to a model through the Pi SDK and writes
a cited Org entry to `OUTPUT/YYYY/MM/YYYY-MM-DD.org`:

```bash
recall journal build --root ~/.local/share/recall/replays/local \
  --include-root ~/.local/share/recall/replays/telegram \
  --people-root ~/.local/share/recall/archive \
  --from 2026-03-31 --to 2026-03-31 --timezone America/Edmonton \
  --author "Your name" --select default --output ~/org/journal
```

It needs `RECALL_NODE_EXECUTABLE` and `RECALL_PI_SDK` (absolute paths, or
`--node-executable` and `--pi-sdk`) and a Pi login under `PI_CODING_AGENT_DIR`
(default `~/.pi/agent`). The default model is `openai-codex/gpt-6.2-sol:medium`;
override it with `--model` or `RECALL_JOURNAL_MODEL`, for example a cheaper route
for a long historical backfill. Every call sends evidence to that provider.

Unchanged days reuse their saved revision without a model call; `--regenerate`
asks for a new one. The model counts as input: building a day that already has
an entry with another model, including after the default changes, replaces it,
so list only days without entries when switching. Recall never overwrites an
entry you edited. A draft that fails citation checks is kept under
`data/derived/journal-failures/` and the old entry stays. Citation checks prove
each footnote points at real evidence, not that the prose is right.

### Choosing what the model sees

`--select default` applies the `default-v4` rule to each day:

1. Omit an entire event if its text, subject or other metadata sent to the
   model contains a likely password, API key, token or private key.
2. Drop email tagged `bulk`, `marketing`, `automated`, `transactional` or
   `empty_body`.
3. Keep at most 40 photos from your library and 40 from messages, with described,
   favorite and named ones first, then an even spread over the day.
4. While the request is over budget, drop the largest remaining email, then
   photos, then the largest remaining other events.

Text is never truncated. The rule and each omission are saved with the revision,
and the entry's Evidence section states how many events were left out. The budget
is 393,216 bytes of user plus system prompt (`--max-input-bytes`). The
credential screen is a pattern match, not a guarantee.

### People and names

`--people-root ARCHIVE` reads that root's identities, read-only, so evidence names
resolved people instead of raw handles. Optional relationships and preferred names
go in the root's private `config/journal/people.toml`:

```toml
[[person]]
author = "Example"
person_id = "person_casey"
relationship = "my spouse"
preferred_names = ["Caz"]
evidence = ["Author confirmed this relationship on 2026-03-31."]
valid_from = "2026-03-31"
```

These names become model input. Without `--people-root`, no identities are read.

### Without a model

```bash
packet="$(recall journal prepare --root /path/to/replay --date 2026-03-31 \
  --author "Your name" --timezone America/Edmonton)"
recall journal inspect --packet "$packet" --require-current
recall journal inspect --revision /path/to/revision/journal.org
```

`prepare` freezes a day's evidence and prompt into a hash-checked packet.
`inspect` checks a packet or saved revision and its citations; `--require-current`
also fails when the evidence has changed since.

## Identities

Identities are the handles evidence shows: Slack users, Telegram users, phone
numbers, email addresses. A person ties identities together. Slack and Google
Messages capture record theirs as they go; `recall entities sync SOURCE --date DAY`
records a day's for Telegram, iMessage or email.

```bash
recall entities sync contacts --dir ~/.local/share/contacts
recall entities show unresolved --suggested-only
recall entities show people
recall entities match
```

`entities sync contacts` turns each vCard into a person with its phones (as E.164)
and emails, joins it to an existing person who owns one of those handles, then runs
`entities match`. A number on two cards names neither. Deleted cards are not
removed. `entities match` can merge people, so check `show unresolved` first.
Manual overrides go in `config/entity-resolution/manual.toml`
([example](../config/entity-resolution/manual.toml.example)).

A database from an older schema is refused rather than altered. `recall migrate`
backs it up under `data/state/backups/`, then adds the missing columns.

## Attachments and duplicates

Recall keeps attachment metadata, not the files, except for those carried in a
Messages export.

```bash
recall artifacts show --date 2026-03-31 --source slack
recall artifacts verify --date 2026-03-31 --source bluebubbles --root ~/.local/share/recall/bluebubbles --json
recall events overlaps --source telegram --account personal
```

`artifacts verify` checks stored files against their recorded size and SHA-256,
offline. `events overlaps` lists Telegram and iMessage messages saved more than
once, with every raw observation; it changes nothing.

## Backups

Back up `RECALL_HOME` whole: raw captures, `data/state/` (identities, cursors and
the Telegram TDLib state and pending queue), the BlueBubbles root, replays, and
journal revisions under `data/derived/`. Maildir and calendars stay authoritative
for email and calendar. Git ignores private data; that is not a backup.
