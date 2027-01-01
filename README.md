# Logpile

**Your Claude Code and Codex sessions, indexed and legible.**

Logpile turns the JSONL session files your agent CLIs leave on disk into something you can actually browse — filtered by repo, activity (wrote files? ran tests? committed?), status (success / partial / failed / exploration), and workflow origin (your direct work vs. delegated agents vs. pipeline runs). A publish queue reviews each session for secrets and PII before anything goes on a public profile.

Site: **[logpile.ai](https://logpile.ai)**
Source: **[github.com/MaxGhenis/logpile](https://github.com/MaxGhenis/logpile)**

---

## Quick start

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[Bun](https://bun.sh/docs/installation), then use the checkout wrapper as the
canonical entry point:

```bash
git clone https://github.com/MaxGhenis/logpile ~/logpile && cd ~/logpile
./logpile.sh sync          # bootstrap and index local CC and Codex sessions
./logpile.sh search "thing I asked about"
./logpile.sh serve         # open http://127.0.0.1:5002
```

`logpile.sh` checks its prerequisites, creates `.venv`, installs the Python
package, and uses `web/bun.lock` when it installs web dependencies. It also
resolves symlink chains, so you can optionally link it into a directory already
on `PATH` (for example, `ln -s ~/logpile/logpile.sh ~/bin/logpile`).

`./logpile.sh serve` builds and starts the Next.js app. Add `--dev` for HMR during development. Add `--public` to expose only public sessions and profiles (safe for hosted instances).

Logpile is local-first by default. Nothing leaves your machine unless you opt into the cloud backend with `LOGPILE_BACKEND=cloud`, `--backend cloud`, or the `logpile backup` or `logpile archive` commands. An upload of readable transcripts also needs `--readable`.

---

## What Logpile gives you

### Session archive with real filters
Not just a JSONL viewer — filter by repo, git branch, activity (wrote files, ran tests, built, committed), session status, and workflow origin.

### Workflow lens
Every analytics page splits by *how the session started*: your direct work, delegated sub-agents, pipeline evals, meta-scaffolding, or system-generated. Stop mixing "what I coded this week" with what your test runners did overnight.

### Publish queue with secret/PII scanning
`unlisted` is a local/link-only state and does not require review. Before a session can become `public`, Logpile scans its transcript and rendered metadata, stores the reviewed transcript and metadata hashes plus an immutable artifact, and flags findings by severity. Transcript or public-metadata drift revokes and requeues the publication. You get a recommended visibility and a list of evidence, per session, so the public gate is an actual review, not guesswork.

Rendered operator metadata (display name, bio, and avatar URL) is part of that
review fingerprint. Editing it revokes affected public sessions, and the public
profile stays hidden until at least one current session is reviewed again.

### Context explosion analysis
For Codex: detects fork-swarm roots whose children are carrying large inherited-context burden. Surfaces cached-input share, child-token share, spawn depth, and warnings like "mostly inherited context", "fork swarm", "giant child sessions". Tells you where your token budget is actually going.

### Operator profiles at `/u/<username>`
Public-by-default pages showing session counts, activity stats (files written, test runs, builds, commits), top repos and tools, and a curated recent-sessions feed with status badges and summaries.

---

## Architecture

```
┌─ Python CLI (logpile)            ┌─ Next.js 16 app (web/)
│  - sync (JSONL → SQLite/R2)      │  - dashboard, sessions, profiles
│  - publish queue / review        │  - reads SQLite via better-sqlite3
│  - visibility rules engine       │  - Tailwind 4, Recharts
└────┬──────────────────────────┐  └───┬──────────────────────────┐
     │                          │      │                          │
     ▼                          ▼      │                          ▼
   sessions table       shared/*.jsonl │                     browser UI
     (SQLite)          (local cache)   │
                                       ▼
                            /api/publish/review/[id]
                            (shells to Python publish.py
                             for secret/PII scanning)
```

**Why split like this?** The parsing and scanning logic is Python (one source of truth, covered by the CLI test suite). The UI is TypeScript (DX you'd actually want for a read-heavy app). The catalog views in SQLite are the contract between them, and the one awkward boundary (review file scanning) shells to Python on demand.

---

## Commands

### `logpile sync`

Indexes your local session JSONL files into SQLite by default. Use `--backend cloud` to upload immutable raw logs to R2/S3 and index exact chunks in Supabase/Postgres, or `--backend both` to do both. The upload is readable text and leaves nothing out, so it needs `--readable` and doesn't run in a Claude Code, Codex or Gemini session. `logpile archive` is the encrypted way that keeps to your lists.

```
Options:
  --shared PATH                 Shared directory    [default: ~/logpile/shared]
  --db PATH                     SQLite database     [default: ~/logpile/logpile.db]
  --backend MODE                local | cloud | both [default: local]
  --readable                    Owner: yes, upload readable text (cloud, both)
  --username TEXT               Override system username
  --machine TEXT                Override hostname
  --budget SECONDS              Wall-clock budget, 0 = unlimited [default: 900]
  --min-free-gib N              Free-space floor               [default: 40]
  --min-free-gib-with-snapshot N
                                Floor while a Time Machine local snapshot
                                exists                          [default: 60]
  --disk-guard/--no-disk-guard  Check free space before and during sync
  -v, --verbose                 Print each file processed
```

The budget and disk options also read `LOGPILE_SYNC_BUDGET_SECONDS`,
`LOGPILE_SYNC_MIN_FREE_GIB`, `LOGPILE_SYNC_MIN_FREE_GIB_WITH_SNAPSHOT` and
`LOGPILE_SYNC_DISK_GUARD`.

#### Incremental, bounded sync

Agent transcripts are append-only while their session runs, so parsing,
search indexing and row writes are proportional to what was appended (hashing
still reads each changed transcript to prove its prefix is unchanged):

- **One read per changed transcript.** A single pass hashes exactly the bytes
  present when the file was opened (the session's `file_hash`) and, in the
  same pass, the prefixes a resumed parse or search index must verify.
- **Resumable parse states.** Transcripts of at least 1 MiB written in the
  last three days keep their parser state in `logpile.db.parse-state/`
  (one 0600 SQLite file each, deleted once the transcript goes idle). The next
  sync resumes after the last complete line it parsed, but only when the file
  is the same inode and the bytes before that point hash exactly as before;
  anything else reparses from byte 0. An unterminated last line is counted
  (as a full parse would) but never committed to the state, so completing it
  later is not double counted. `transcript_checkpoints` names the exact state
  commit, so a state that ran ahead of a rolled-back transaction is discarded.
  A session with an inline privacy marker keeps no parse state, only where
  its marker sits, which is all a full parse would return.
- **Write-minimal rows.** Tool calls, session paths, daily usage and message
  claims are diffed against what the database already holds; unchanged rows,
  and their index entries, are not rewritten. Search documents for bytes
  already indexed stay in place and only the appended records are added.
- **Settled rows stay settled.** A session run from `/` has no repository
  name, and tool calls without file arguments leave no path rows. Those used
  to look like "never computed" and were reparsed on every sync; rows now
  carry `structure_version`, and a stamped row is only reparsed when its
  bytes or a parser version change.
- **Exact archival copies.** The shared copy is cut to the bytes that were
  hashed, so a transcript that grows between hashing and copying no longer
  fails verification on every sync.
- **Wall-clock budget.** When the budget runs out, sync stops at the next
  session boundary, finishes this run's native refreshes, commits, and exits
  with `Local done: … (stopped early: …)`. Sessions it finished are unchanged
  next time, so the next run moves on; every run finishes at least one
  session, and after a cut-short pass the next run starts with the other
  source. Refreshes owed by an interrupted run wait in `native_refresh_queue`.
- **Disk guard.** Sync does not start (exit status 75) when the database or
  shared volume has less than 40 GiB free, or less than 60 GiB while a Time
  Machine local snapshot exists, and it stops early if a running sync crosses
  the floor. On APFS every rewritten page is copy-on-write and a local
  snapshot keeps the old block, so page churn costs real space until the
  snapshot expires.
- **SIGTERM** stops at the next session boundary the same way and skips
  the end-of-run backfills (their work stays queued); a second SIGTERM
  terminates the process as it would have without the handler.
- **One copy per session id.** When the same Claude session id has a
  transcript under several project directories, only the most recently
  modified copy is synced, so the session's row no longer flips between
  copies (reparsing all of them) on every run. If that one doesn't extend the
  stored copy, the next one is tried.
- **Stored copies only grow.** A transcript replaces its stored copy only if it
  begins with every byte of it. If it has become shorter or different, the
  copy, the row, the search text and the usage stay as they are, and sync prints
  how many sessions it left alone. `sync -v` names them, but for private and
  hidden ones. A privacy marker in such a file still counts.
- **Different text is kept too.** If a transcript has text that its stored copy
  doesn't have, sync stores the whole transcript in
  `.shared-private/.other-texts/`, and that file grows with it. It is neither
  indexed nor searched, published or uploaded. If the local rules close that
  place, nothing is stored there, and `sync -v` says so.

Scans `~/.claude/projects/**/*.jsonl` plus every Codex rollout root —
`~/.codex/sessions`, `~/.codex/archived_sessions`, `~/.codex-2/sessions`,
`~/.codex-3/sessions`, and OpenClaw codex homes
(`~/.openclaw/agents/*/agent/codex-home/sessions`) — extracts repo metadata,
activity counts, narrative fields, and origin classification, then writes to
SQLite. If a rollout stem exists in more than one root (mid-archive race),
the live `sessions/` copy wins. Unchanged files are skipped on a size+mtime
fast path, so multi-GB immutable archives are hashed once, not every sync.
Logpile intentionally keeps archival shared copies. Before copying, sync prints
the planned copy count/volume and available free space; it refuses an
insufficient-space plan. A source hash/mtime is committed only after the shared
copy matches that hash, and failed verification is persisted for retry.

On macOS with APFS, each shared copy is a `clonefile(2)` clone: an independent
0600 file that shares data blocks with its source until either one changes, so
it still survives the source being appended or deleted but costs almost no
space. Other platforms and volumes (or a cross-volume shared directory) fall
back to a byte copy, as does a source carrying the immutable (`uchg`),
append-only (`uappnd`) or any superuser file flag. A clone keeps its source's
modified time and extended attributes. It drops the source's other BSD file
flags except `compressed`, which marks where a compressed file's bytes live. The
free-space preflight stays byte-based because any copy may take the fallback.

#### Token accounting

- **Codex** `token_count` events carry *cumulative* counters, and resuming or
  forking a session writes a new rollout file that replays the whole prior
  history under a fresh session id. Sync requires the structural fork prefix
  (the leaf metadata followed by its exact `forked_from_id`) and finds the
  first native task from Codex's task clocks; it does not infer replay from
  same-second timestamps. The terminal inherited counter state becomes the
  baseline, while explicit all-zero resets start new billing epochs whose
  deltas are summed. Replayed messages/tool calls are not re-counted, fresh
  files retain all live work, and multi-second copied prefixes stay inherited.
  (`first_user_message` is still taken from the replay so resumed sessions
  keep their topic.)
- **Claude Code** assistant records are deduplicated by `message.id` within a
  file, and cache writes (`cache_creation_input_tokens`, split 5m/1h/unknown)
  are captured alongside fresh input and cache reads. Fallback records use the
  usage iteration whose complete token tuple matches the top-level result;
  contradictory or incomplete subtype data is retained as an explicit unknown
  remainder, so the subtype sum always equals total cache creation.
  `total_input_tokens = fresh + cache_creation + cache_read`.
- **Per-day usage** (`session_daily_usage`) buckets tokens, messages, and
  tool calls by the UTC day of the underlying events. Date-bucketed rollups
  (`logpile stats` by-month, the per-day charts in both web UIs) read the
  `session_daily_effective` view, which falls back to start-date attribution
  for sessions not yet re-synced — a session spanning weeks no longer dumps
  all its usage on its start date. Usage without an attributable timestamp is
  persisted on a deterministic residual day with `approximated = 1`, and every
  daily component is required to sum to its session total.

##### Cross-session dedup (`native_*` columns)

Resuming a *Claude Code* session copies prior history into a new file and
re-stamps each record's `sessionId`, so replayed Claude messages are locally
indistinguishable from native ones — but they keep their original
`message.id`, `requestId`, `uuid`, and timestamps. Sync stores every parsed
assistant-message occurrence in `message_claims` under the same key the
usage-tracker pipeline uses (`message.id:requestId`); among the sessions
containing a message, the owner is the one with the smallest
`(last_timestamp, first_timestamp, session_id)` — the earliest-ending
transcript, i.e. the session where the message actually ran (a resume copy
always ends at or after its source). That min-rule is order-independent, so
re-parsing files in any order, changing a session's rank, or removing a prior
winner immediately derives the same owner from all remaining occurrences.

Every token column therefore exists in two flavors:

- `total_input_tokens` etc. — **transcript semantics**: what this session's
  file contains, including history inherited through a resume. Correct for
  "how big was this session's context", double-counts across a resume chain.
- `native_total_input_tokens` etc. (plus `native_assistant_message_count`) —
  **native semantics**: usage first attributed to this session. Summing
  native columns across sessions never double-counts. For Codex, parse-time
  replay handling already makes transcript totals live-only, so native
  mirrors them; for pre-claims Claude rows whose bytes are gone everywhere,
  native falls back to mirroring transcript totals.

Aggregates (`logpile stats`, dashboard totals, per-day charts, per-user and
per-repo rollups) read `native_*`. Per-session rows in the UI still show
transcript totals. `user_message_count` and `tool_call_count` remain
transcript-level everywhere (only assistant records carry the identity
needed for claims).

### `logpile reclone-shared`

One-time migration for shared copies written before sync cloned. It reclaims
the space of every shared copy that is byte-identical to a source that still
exists:

```bash
./logpile.sh reclone-shared            # dry run: counts, bytes, projected free space
./logpile.sh reclone-shared --apply    # replace verified copies with clones
```

```
Options:
  --apply                  Replace verified identical copies (default: dry run)
  --db PATH                SQLite database    [default: ~/logpile/logpile.db]
  --shared-dir PATH        Shared directory   [default: ~/logpile/shared]
  -v, --verbose            Print every file decision
```

For each `sessions.shared_path` under the shared directory or its private
archive (`.shared-private`), the command requires the shared copy and
`source_path` to be regular files (no symlinks) on the same volume, with the
same size and the same full sha256. It skips a copy that is already a clone of
its source (the two share an APFS clone id) without hashing it. It never
touches a copy with other hard links, because replacing one name would free
nothing, or a copy whose source is gone, because that copy is the sole survivor.

With `--apply` it clones the source into a temporary sibling. It checks that
the clone's sha256 matches the shared copy and that the shared copy has not
changed since it was hashed. Then it swaps the clone into place atomically with
`renamex_np(RENAME_SWAP)`, and the result has mode 0600. The swap fails, rather
than recreating the file, if a visibility change (`logpile private`, for
example) moved the copy away in the meantime. If another file replaced the copy,
or it changed in place, that file gets its name back. A volume that cannot swap
is skipped. Each file is always either the old full copy or a verified clone,
so the run is safe to interrupt, even with `kill -9`.

A killed or interrupted run can leave a `*.tmp-sync` staging file. The next
run removes a staging file once it is more than 10 minutes old, but only if it
is byte-identical to both the copy beside it and that copy's source, and none of
the three changed while they were compared. Logpile never writes sources, so
those bytes survive the removal. It reports any other staging file and leaves
it in place. `logpile sync` never removes staging files. A file left by a
killed sync becomes removable once a later sync has published the same bytes
beside it and the source still holds them.

The command holds the sync lock for the whole run and exits with status 75 if a
sync already holds it. It creates the lock file if it is missing. It opens the
database read-only. SQLite may still create empty `-wal` and `-shm` sidecar
files next to a WAL-mode database. The report lists skips by reason and `df`
free space before and after. It gives two reclaim figures:

- **Frees now**: the old copies' APFS private bytes, which deleting them frees
  immediately.
- **Frees up to**: their allocated bytes.

The two differ when an APFS snapshot, such as a Time Machine local snapshot
(`tmutil listlocalsnapshots /`), or another clone still holds the old copies'
blocks. Blocks a snapshot holds come back only when that snapshot is deleted.

### `logpile search` / `logpile show` / `logpile status`

Normal search reads the extracted-text FTS5 index in local SQLite. It indexes
session goals, summaries, cleaned first-user titles, repository/project names,
and user and assistant prose only; tool payloads, thinking/reasoning,
harness-injected records, encrypted/base64 blobs (including any unbroken
64+-character token, so full SHA-256 digests in prose need `--raw`), and
non-text blocks are excluded. A first sync after a search-schema upgrade
builds the index in resumable batches. Structured fields rank ahead of
transcript body matches, with newest sessions breaking equal-score ties.
Very common terms rank the best few thousand candidates per tier first,
deepening automatically until enough distinct sessions qualify — the cut
never decides membership — and public-mode results omit numeric relevance
scores.

```bash
# Search all local/operator-visible sessions, including private archives.
logpile search "specific thing x"
logpile show <session-id>
logpile status

# Apply the public listing gate, or explicitly inspect raw records.
logpile search "specific thing x" --public
logpile search "specific thing x" --backend local --raw
LOGPILE_SUPABASE_DB_URL="postgresql://..." \
  logpile search "specific thing x" --backend cloud --raw
```

Local extracted search is the default even when cloud credentials are set, so
raw cloud chunks can never silently become the normal result path. `--raw` is
an explicit forensic mode and may match tool or opaque payloads. Cloud raw
mode reads Supabase/Postgres chunks and links them back to immutable objects
in R2/S3. Raw mode cannot be combined with `--public`, because mutable raw
paths are not the reviewed public artifact.

### `logpile db-backup`

Creates a snapshot-consistent copy of the local SQLite metadata database with
SQLite `VACUUM INTO`, then verifies the result with `quick_check`:

```bash
mkdir -p ~/backups
./logpile.sh db-backup ~/backups/logpile-$(date +%F).db

# Back up a non-default database.
./logpile.sh db-backup ~/backups/team.db --db /path/to/logpile.db
```

This preserves the catalog metadata that cannot be rebuilt from transcripts,
including profiles, visibility and review decisions, and rules. It does not
copy transcript JSONL files. Preserve those separately with the cloud backup
workflow below or an appropriate filesystem backup; do not copy or commit the
live `logpile.db` while WAL mode is active.

### `logpile archive`

Keeps whole sessions, encrypted, in private Cloudflare R2 storage. Each session is
compressed and encrypted with [age](https://age-encryption.org) on this machine
before it is sent, then downloaded, decrypted and compared file by file before
it counts as archived. Object names tell nothing. Nothing local is changed or
deleted, and nothing in the bucket is replaced or deleted.

It needs age 1.3 or later, zstd and the `cloud` extra. It uses the same R2
settings as `logpile backup`. For another S3 service, set `LOGPILE_R2_ENDPOINT_URL`
instead of the account ID; only R2 has been tested.

```bash
# Owner, in a plain terminal: make the key and keep its ten words in two places,
# with the dashes and in small letters. Keep a copy of the .age file it names too.
logpile archive init

# Count what may go up. Contacts nothing.
logpile archive plan

# Upload. Safe to stop and run again. It starts with a trial of 25 sessions.
logpile archive push

# Compare the bucket with the catalog. The owner adds --open to decrypt too.
logpile archive verify
logpile archive verify --open

# Bring one session back exactly, or all of them.
logpile archive restore SESSION_ID
logpile archive restore --all
```

A session's ID is the name of its `.jsonl` file.

On a new computer, or after this one is lost, you need the ten words and the
sign-in to the storage account, and nothing else from the old computer. So keep
that sign-in somewhere other than on this computer. The account shows the bucket's
name and the account ID, and there you can make a new access key. Install Logpile
with the `cloud` extra, age and zstd, set the bucket's settings
(`LOGPILE_R2_BUCKET`, `LOGPILE_R2_ACCOUNT_ID`, `LOGPILE_R2_ACCESS_KEY_ID` and
`LOGPILE_R2_SECRET_ACCESS_KEY`), and run in a plain terminal:

```bash
# Take the sealed key from the bucket and learn what the archive holds.
logpile archive rebuild

# Bring everything back to where it was in the home folder, or into a new folder.
logpile archive restore --all
logpile archive restore --all --to ~/restored-sessions
```

Both ask for the ten words: in small letters with a dash between each two, as age
showed them. `rebuild` first tries this machine's copy of the key, if there is
one, then the bucket's, says which, and asks for the words each time. If no copy
opens, check the words and run it again. If they are right, the copies are
damaged: use the one you kept, with `logpile archive rebuild --key FILE`. With
`--to`, all sessions lie side by side in that folder, without their project
folders. Restored files keep their old dates, so Claude Code may soon tidy them away
again from the home folder. The archive still has them, and with `--to` they go
where Claude Code doesn't look.

A restore never replaces a file. Each session comes
back in its newest version; if that one is damaged, in the newest whole one, and
the command says so. It ends with exit 1 if any session isn't back in its newest
version, also if the bucket lists something that `rebuild` couldn't read. If it
stops, run it again: it goes on with what isn't there yet.

To upload from the new computer too, run `logpile sync` first, and write
`policy.json` and its lists again (see below) or bring them from a backup. They
aren't in the bucket. Don't run `init` there: it makes the key of a new archive. A
push leaves out every session with a file that is gone, changing or unreadable,
counts it and tries again next time.

`push` sends only what `~/.logpile-archive/policy.json` allows, and leaves out
and counts everything else:

```json
{
  "allow": ["~/archive/allowed-repositories.txt"],
  "exclude": ["~/archive/excluded.txt"],
  "exclude_ids": ["~/archive/excluded-session-ids.txt"],
  "unsure_words": ["~/archive/mail-and-chat-tools.txt"],
  "neutral": ["~/archive/shared-tool-folders.txt"]
}
```

Each file has one entry per line. Excluded lines take the forms
`prefix PATH`, `path-contains TEXT`, `component-contains TEXT`,
`name-contains TEXT`, `ids-file FILE` and `endings-file FILE`; a file may be
pinned as `FILE@SHA256`. A missing, empty or unreadable list stops the run. A
session is also left out when it, a parent or a subagent used a folder that is
not allowed, or when its text names an excluded folder or session, any path in
the home folder that is not allowed, or an unsure word. Sessions that hold
pictures or binary files, or that used an MCP server or another connected
account, are left out too, because their content cannot be judged by its text.
A session goes up with its whole folder, and one file is enough to keep it here:
one that carries a privacy marker, or that the local rules or the list of hidden
sessions close (both are described below, and asked again right before each
session is read and sent). If you made a session with a marker visible again, it
stays here as well, and `push` counts these sessions by themselves.
A session goes up only if every value these rules need was read whole; one that
is cut, missing or can't be parsed keeps the session here.
What such a session says in plain words without a name, path or tool on these
lists goes unnoticed, so keep the allow list to public code.

The private key never reaches the screen, and reaches the disk and the bucket
only sealed with the ten words. Whoever loses every copy of the words loses the
archive. Restores need access to the bucket and the words, not this machine or Logpile:
the bucket holds the sealed key and instructions for age, zstd and tar.

Each stored version of a session is two objects under `sessions/ID/`: `data`,
the session itself, and a small `record-SHA256` that says what it is, named by
the hash of its own encrypted bytes. Both are written once. No object has an
order or a link to another session, so a stop, a lost object or a second machine
never affects more than one version. What the archive holds is what the bucket
shows, and `~/.logpile-archive/catalog.db` only remembers it.

The first `push` chooses up to 25 sessions and sends no others until the owner
has opened all that were stored, with `verify --open`. If some of them can't be
stored, the owner goes on to the next ones with `push --new-trial`.

`verify` looks at the whole list of objects, downloads what is in doubt and a
random sample (`--all`: every version, but not a damaged one that a good one has
replaced), and compares the bytes. A version that is damaged or gone is sent again
by the next `push` if its files are still here, and is reported every time until a
good version has the same bytes. A listing is never believed about something it
leaves out: `verify` asks for the data of every such version by name, and `push`
for the data and records of the sessions it is about to skip. An object that gives
no answer is in doubt until the next look, and the command that asked for it ends
with exit 1. `verify` also checks that the bucket has the sealed key and the
instructions.

`push`, `verify` and `restore` use this machine's key file only if it is byte for
byte the one that the ten words opened, in `init` or `rebuild`. So a damaged key
file is never taken for the archive's key.

`rebuild` adds the sessions that this machine doesn't know yet. It can be stopped
and run again; until one has finished, nothing goes up from this machine. If a
record is lost or damaged, or two contradict each other, it reads the session
itself. Nothing learned that way counts as archived before it was downloaded. If
what this machine noted about a session turns out wrong, that note counts for
nothing, and `push`, `verify` and `restore` say so, until `rebuild` has asked the
session itself and noted what it says. That is the only thing that changes what is
known already. `push` says how many sessions are noted
here and how many of them the bucket lists. Write that number down: a new machine
can't tell that someone removed one.

Sizes, upload times and the number of sessions stay visible to the storage
provider. A restore brings back bytes, times and ordinary permissions. Empty
folders, extended attributes and creation times are not kept.
`logpile backup push` and `logpile sync` with a cloud backend are separate: they
upload transcripts without this encryption and without these lists. They only run
with `--readable`, and never where there are local rules (`~/.logpile-rules`) or in
a Claude Code, Codex or Gemini session.

### `logpile backup`

Backs up immutable raw logs to object storage and indexes exact searchable chunks in Supabase/Postgres. This is not a summarization path: message text, tool inputs, and tool outputs are chunked from the original JSONL so searches can link back to exact raw records.

```bash
# See the exact local files and bytes that would be preserved.
logpile backup plan

# Print the Postgres schema for Supabase.
logpile backup schema

# Upload raw objects to R2/S3 and index exact chunks in Supabase Postgres.
LOGPILE_SUPABASE_DB_URL="postgresql://..." \
LOGPILE_R2_ACCOUNT_ID="..." \
LOGPILE_R2_BUCKET="logpile-raw" \
LOGPILE_R2_ACCESS_KEY_ID="..." \
LOGPILE_R2_SECRET_ACCESS_KEY="..." \
logpile backup push --readable

# Rehydrate a new database from local originals without duplicating sha256s already indexed.
logpile backup push --readable --missing --defer-search-index

# Search the exact raw chunks, not summaries.
logpile backup search "specific thing x"

# Build/rebuild searchable chunks from raw objects already in R2/S3.
logpile backup index --missing

# Rebuild from content-addressed R2/S3 objects when the Postgres manifest is absent.
logpile backup index --from-r2 --missing

# For large imports, defer and build the full-text search index once afterward.
logpile backup index --from-r2 --missing --defer-search-index
logpile backup search-index
```

Install cloud support with `uv pip install -e '.[cloud]'`. Backup uses the same
Claude, Codex, alternate Codex-home, and OpenClaw discovery roots as sync. Pass
`--db` and `--shared` when they differ from the defaults so sole-survivor shared
artifacts whose native source rotated away are included too; byte-identical
files are deduplicated by SHA-256. Raw objects are stored under
content-addressed keys such as `raw/sha256/ab/<sha256>.jsonl`; Postgres stores
object manifests, source paths, byte ranges, and exact searchable text chunks.
Full-text search is indexed by default, while substring search falls back to a
direct scan so bulk imports do not create a very large trigram index unless a
deployment chooses to add one later. The backup command never deletes local
files.

### `logpile serve`

Starts the Next.js web app. Serving is intentionally source-checkout-only: the
Python wheel does not package either web UI. From a wheel install, `logpile
serve` exits with instructions to clone the source checkout. The Python-only
core commands (`sync`, `stats`, `search`, and `db-backup`) continue to work from
the wheel.

```
Options:
  --shared PATH     Shared directory
  --db PATH         SQLite database
  --host TEXT       Bind address        [default: 127.0.0.1]
  --port INTEGER    Port                [default: 5002]
  --public          Public read-only mode
  --unsafe-network  Allow private mode beyond loopback
  --dev             Next.js dev server with HMR
```

Private mode is unauthenticated and refuses non-loopback bind addresses unless
you explicitly pass `--unsafe-network`. Public mode may bind to a network
interface without that override.

`--public` mode enforces the hosted contract:
- only `public` sessions appear in listings and aggregate APIs
- `unlisted` sessions are local/link artifacts and are never served
- `private` sessions are hidden entirely
- public transcripts come only from hash-verified immutable reviewed artifacts
- `/publish` queue is unavailable

### `logpile publish queue`

Prints the publish review queue as JSON — pending sessions plus review findings.

```
Options:
  --visibility [pending|all|private|unlisted|public|needs_changes]
  --status     [exploration|success|partial|failed]
  --origin     [human_direct|human_delegated|pipeline_eval|meta_scaffolding|system_generated]
  --user       <slug-or-username>
  --limit      <int, 1–200>
  --reviews / --no-reviews
  --json
```

### `logpile publish review <session-id>`

Scans one session's transcript for secrets/PII and prints a recommendation + findings as JSON.

### `logpile publish approve <session-id>` / `logpile publish apply <session-id>`

Apply a reviewed visibility decision. Defaults to `--visibility unlisted`. `--force` overrides the review recommendation. A `public` decision records the reviewed SHA-256 and immutable artifact; later source drift revokes and requeues that revision.

### `logpile private <session-id>` / `logpile visibility <session-id> <level>`

Set session visibility manually. Manual settings win over rules. Moving to
`unlisted` is allowed without review, emits an explicit local/link-only
warning, and is audited. Moving to `public` is rejected until the current
revision has a successful publish review.

### `logpile users` / `logpile user <username>`

Inspect or update user metadata (display name, bio, avatar, profile visibility, default session visibility).

### `logpile rules <add|list|apply|test|delete>`

Automatic session visibility rules per user. See the [rules reference](#visibility-rules) below.

---

## Privacy model

Three session visibility levels:

| Level | In listings | Direct-link | Profile totals | Public mode |
|---|---|---|---|---|
| `public` | ✓ | ✓ | ✓ | ✓ visible |
| `unlisted` | hidden | ✓ (local/private mode) | ✓ (local/private mode) | hidden entirely |
| `private` | hidden | hidden | — | hidden entirely |

Plus matching profile visibility at `/u/<username>`.

### Three layers of control

1. **Manual** — `logpile private <id>` / `logpile visibility <id> <level>`. Always wins.
2. **Rules** — per-user patterns matched by `project`, `source_path`, `first_user_message`, `model`, `machine`, or `username`. See below.
3. **Default** — user's `default_session_visibility`, applied to any session without a manual setting or matching rule.

Once private, a session stays private until you change that by hand. No sync makes it
visible again, and neither does a changed or deleted rule or default. To release one
session, run `logpile visibility <id> unlisted`. To let the rules and defaults decide
about all sessions that they made private, run `logpile rules apply --include-private`.

### Visibility rules

```bash
# Make all CC demo-project sessions private
logpile rules add maxghenis \
  --source-scope claudecode --field project --mode contains --pattern demo \
  --visibility private

# Fuzzily match first prompts and mark them unlisted
logpile rules add maxghenis \
  --source-scope codex --field first_user_message --mode fuzzy \
  --pattern "client work" --threshold 0.70 --visibility unlisted

# Recompute all non-manual sessions with current rules
logpile rules apply --user maxghenis
```

Rules support modes `equals`, `contains`, `prefix`, `suffix`, `regex`, `fuzzy` (with `--threshold`). Precedence: manual > first enabled rule by priority > user default.

### Ignore files and inline markers

`~/.logpile-rules` names a Python file that says which transcripts no script may
open on this machine. The file holds one function, `closed(paths)`, which returns
the ones among them that must stay closed. Before a sync reads a new or changed
transcript, or its own copy of one, it asks about all the files and folders that
it knows of the session: where they lie, where the session ran, and its
repository. If one of them is closed, so is the session. Any doubt closes: with a
missing or broken rule file a sync stops, and once rules were in use, it also
stops if the setting is gone. Write `none` into it to sync without rules again.

- A file may name a folder that nothing told of before. So each one is looked at
  before anything of it is used, for every folder that its records give, and for
  the repository around each. If one is closed, the file isn't opened again. If
  it names none and the index knows none, it is looked at again once it has grown.
- Git names the repository. It can't once the folder is gone, so for a deleted
  worktree the rule file must know the worktree's own path.
- If one of a session's several files names no folder, another one may count for it.
- What is in the index already stays there, and stays searchable.
- `logpile may-move`, `logpile archive plan` and `logpile archive push` ask the
  rules too, and a push asks about every file in a session's folder.
  `logpile show`, `logpile search --raw`,
  `logpile publish`, `logpile reclone-shared` and the web page don't. A cloud sync
  and `logpile backup plan` and `push`, a dry run too, would read every file, so
  they don't run where there are rules, nor in a Claude Code, Codex or Gemini
  session.

`~/.logpile-ignore` (and legacy `~/.agentus-ignore`) skip files at sync time, gitignore-style:

```
*salary*
*password*
-Users-maxghenis-personal-*
```

Or add `# logpile:private` (or `# agentus:private`, `# ccshare:private`) anywhere in the first user message of a session to mark it private at sync time.
If a session has several files, a marker in any of them counts, and it still counts
when that file is gone. After you have made such a session visible by hand, its marker
counts again only when the file with it changes.

### Keys and passwords are masked

`search`, `search --raw` and `show` print the keys and passwords they recognize as
`[MASKED]`, always. They mask the whole text before they cut an excerpt from it,
and print nothing if masking fails. Whoever reads a raw session log directly can
pipe it through the same function first: `rg PATTERN FILE | logpile mask`.

Recognized are the usual shapes of keys and what stands next to a word such as
`password` or `api_key`. A key without a typical shape in the middle of text, a
password made of plain words and a key whose beginning was cut off get through,
and a search that finds something still says that the text is there. Only
replacing a key makes it safe. The files, the database and the web pages aren't
changed by this; the publish review has its own check.

### Hide single sessions from every search and page

`logpile.db.hidden`, beside the database, lists sessions that Logpile must not
show, one SHA-256 per line: `printf %s SESSION_ID | shasum -a 256`, with the id
as `search` prints it. The name of a folder works too, such as a workflow run's.
Everything below the name that the index can trace to it is hidden too: what lies
in its folder, and sub-agents and Codex forks at any depth. These need a line of
their own: a branch or a resumed copy that Claude Code makes of the session, what
a listed Claude sub-agent or an agent of a listed workflow run starts itself, and
what lies below a session that isn't indexed. To change the list, write a new file
and move it over the old one, so that nobody reads half of it.

- `search` (also `--raw`), `show`, `status`, the publish commands and both web
  pages act as if these sessions weren't there. If the list is empty or can't be
  read, they show nothing and say why. Without the file, nothing is hidden.
- `db-backup` puts the list beside the copy, which still holds everything.
- `backup plan`, `backup push` and searches in the cloud don't run while there is
  a list: not all of their files and rows can be traced to a session.
- The encrypted archive (`logpile archive`) leaves out these sessions, each one that
  has a file with such a name in its folder, and all that its own lists exclude.
- Nothing is deleted. A sync leaves these sessions as they are: it opens neither
  their transcripts nor their stored copies, and takes no new ones below them. It
  may read a new transcript that names a hidden parent only inside. If the list
  can't be read, it stops. `reclone-shared -v` can name their files.
- `stats` still counts them, under their projects' names. A session that quotes
  a hidden one is still shown.
- It is a filter, not a lock: whoever opens the database file, a copy of it or
  the shared folder goes around it. A web server that is already running reads
  the list only when it starts (`web/`) or with each page (`logpile serve --flask`).

### Publish queue

Before publishing anything, `/publish` shows every session needing review with:
- current visibility + status badges
- narrative summary
- recommended visibility from the scanner
- finding count (high / medium severity)
- categories: secrets, PII, structural issues

One-click to `/publish/review/<id>` for full findings with evidence and line numbers.

---

## Web UI pages

| Route | Description |
|---|---|
| `/` | Dashboard — stats, activity chart, CC vs Codex, top tools, errors, recent sessions |
| `/sessions` | Session archive with search, repo/branch/activity/status/origin filters |
| `/sessions/<id>` | Session detail: narrative header + full transcript |
| `/u` | People directory |
| `/u/<username>` | Operator profile — stats, activity, top repos, model mix, recent sessions |
| `/repos` | Repo index |
| `/analysis` | Operator stats, top tools, bash commands, shared utilities, context explosion, runaway sessions, objective relaunches |
| `/publish` | Private publish queue with review findings (hidden in `--public` mode) |

### Public JSON APIs

`/api/sessions`, `/api/users`, `/api/users/<username>`, `/api/users/<username>/stats`, `/api/users/<username>/sessions`. Same visibility rules as the UI.

---

## Multi-user setup

Keep each SQLite database, its WAL/SHM files, and the sync lock on local storage
owned by one host. SQLite WAL relies on same-host shared memory, so multiple
machines must not open one `logpile.db` over NFS, SMB, or another network
filesystem.

For several operators, either keep an independent local index per machine
(using an explicit `--username` for each operator) or run sync and the viewer
on one DB-owning host. The cloud backup/search backend uses R2-compatible object
storage and Postgres when a shared raw-log archive is needed. Back up local
metadata with `logpile db-backup`; do not commit the live database or generated
`shared/` tree to Git.

---

## Development

```bash
uv sync --all-extras               # runtime deps plus dev tools (pytest, ruff)
uv run pytest tests/ -q            # full suite
uv run ruff check logpile/ tests/  # lint
uv run ruff format logpile/ tests/ # format
```

Ruff is pinned exactly (`ruff==0.16.0` in the `dev` dependency group) so lint
and format results don't drift when new ruff releases change the defaults;
bump the pin deliberately and re-run the suite.

## Requirements

- Python 3.11+ (for the sync CLI and publish scanner)
- [uv](https://docs.astral.sh/uv/getting-started/installation/) (for Python environment bootstrap)
- [Bun](https://bun.sh/docs/installation) ≥ 1.3 (for the Next.js app)
- Everything else is local. No external services, no accounts required.

## Legacy compatibility

The project was previously named `ccshare` then `agentus`. Legacy is preserved:

- `agentus` CLI alias still works after reinstall
- `~/agentus/agentus.db` auto-detected if `~/logpile/logpile.db` doesn't exist
- `.agentus-ignore` files still honored
- `# agentus:private` / `# ccshare:private` markers still skip sessions

---

## License

MIT.
