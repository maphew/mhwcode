# import_gemini_threads.py

Idempotent local ingestor that reads Google Takeout `takeout-*.zip` archives in
memory, extracts **My Activity -> Gemini Apps** and **My Activity -> AI Mode**
`MyActivity.json` turns, converts HTML responses to Markdown, deduplicates
entries in SQLite, and pushes new turns into Atuin via `atuin threads push`.

Uses only the Python 3.11+ standard library (PEP 723 `uv` script,
`requires-python = ">=3.11"`, `dependencies = []`). Licensed under MIT.

> **Swamp users:** This directory is the authoritative standalone source. A
> thin Swamp behavior wrapping this script is published as
> `@maphew/atuin/gemini-takeout` in
> [maphew/swamp-extensions](https://github.com/maphew/swamp-extensions).

## Quick start

```bash
# Inspect watch directory and state.db without touching Atuin
uv run --script tools/atuin/gemini-takeout/import_gemini_threads.py --status

# Smoke-test against one archive without mutating state.db or calling Atuin
uv run --script tools/atuin/gemini-takeout/import_gemini_threads.py \
  --file "/path/to/takeout-20261222T000000Z-001.zip" --dry-run --verbose

# Push at most 1 unpushed entry
uv run --script tools/atuin/gemini-takeout/import_gemini_threads.py \
  --file "/path/to/takeout-20261222T000000Z-001.zip" --limit 1 --verbose

# Scan the watch directory (quiet on no-op runs)
uv run --script tools/atuin/gemini-takeout/import_gemini_threads.py --verbose
```

You can also run it directly with `python3` / `python` (3.11+) or install it on
`PATH` with [`uvs`](https://github.com/maphew/uvs):

```bash
uvs install tools/atuin/gemini-takeout/import_gemini_threads.py
import-gemini-threads --status --json
```

When `--watch-dir` does not exist yet, the script logs INFO and exits `0`.

## Modes and JSON output

| Flag | Mutates `state.db`? | Calls `atuin`? | Purpose |
| --- | --- | --- | --- |
| `--status` | No | No | Report watch-dir archive count, DB counts, and last run timestamp |
| `--dry-run` | No | No | Parse and deduplicate, reporting what would be pushed |
| `--mark-seen` | Yes | No | Backfill `pushed_entries` and `pushed_sources` without pushing |
| (default) | Yes | Yes | Push new turns in batches grouped by thread ID |

Pass `--json` to emit a single structured JSON object on stdout (all log lines
go to stderr). Automation and the `@maphew/atuin/gemini-takeout` Swamp
extension rely on this contract.

- `--status --json` returns `mode`, `ok`, `watch_dir`, `watch_dir_exists`,
  `archives_in_watch_dir`, `state_db`, `state_db_exists`, `archives_complete`,
  `archives_partial`, `total_pushed_from_archives`, `pushed_entries`,
  `pushed_sources`, `tracked_threads`, `last_processed_at`, and `errors`.
- Normal, `--dry-run`, and `--mark-seen` with `--json` return `mode`, `ok`,
  `target`, `state_db`, `harness`, `grouping`, `sources`, archive and entry
  counters, `threads` (capped at 200 items), `threads_truncated`, and `errors`.

`--status` cannot be combined with `--mark-seen` or `--repush`. `--mark-seen`
cannot be combined with `--dry-run` or `--repush`.

## Google Takeout export setup

In [Google Takeout](https://takeout.google.com/), schedule delivery to Google
Drive (or download archives locally) with **Activity records** set to **JSON**:

| Selected export | Format | Handling |
| --- | --- | --- |
| `My Activity -> Gemini Apps` | JSON | Ingested as `gemini-app-*` (`model: "gemini-app"`) |
| `My Activity -> AI Mode` | JSON | Ingested as `gemini-ai-mode-*` (`model: "google-ai-mode"`) |
| `Gemini` (Gems, Skills, Actions) | HTML/metadata | Ignored (contains no chat history) |
| `Gemini in Workspace` | Workspace JSON | Not yet supported |

Default `--watch-dir` on all platforms is `~/Takeout`. Override with
`--watch-dir PATH` or `ATUIN_GEMINI_WATCH_DIR`.

## Atuin CLI contract

Verified against `atuin 18.27.0`:

- **Command:** `atuin threads push --harness <HARNESS> --session <SESSION>`
- **Daemon requirement:** `atuin daemon status` must report running and healthy
  before pushing (checked lazily only when unpushed entries exist).
- **Payload:** NDJSON on stdin, one strict `PushedMessage` JSON object per line
  (`v`, `id`, optional `parent`, `role`, `time`, `content`, `model`,
  `provider`, and optional `title`).
- **Dedup:** Atuin natively skips duplicate `(harness, session_id, id)` records.

### Why `--harness antigravity` plus prefixed session IDs

Atuin 18.27.0 does not yet include a dedicated `gemini` harness value, so this
tool defaults to `--harness antigravity` with deterministic session prefixes and
no `cwd`:

- **Gemini Apps:** `--session gemini-app-<group>`, `model: "gemini-app"`,
  `provider: "google-gemini-app"`
- **AI Mode:** `--session gemini-ai-mode-<group>`, `model: "google-ai-mode"`,
  `provider: "google-ai-mode"`

Downstream reporting tools can distinguish these from native Antigravity coding
sessions by matching `gemini-app-*` and `gemini-ai-mode-*`. Override with
`--harness` or `ATUIN_GEMINI_HARNESS`, and filter sources with
`--sources {all,gemini-apps,ai-mode}` or `ATUIN_GEMINI_SOURCES`.

## Thread grouping and parsing

Controlled with `--grouping {auto,day,turn}` or `ATUIN_GEMINI_GROUPING`:

- **`auto` (default):** Gemini Apps extracts conversation IDs from `titleUrl`,
  `details`, or `subtitles` URLs and falls back to UTC day buckets when no URL
  is present. AI Mode splits `safeHtmlItem` `Your prompt:` / `Search's response:`
  markers into alternating turns under a deterministic conversation hash.
- **`day`:** Groups all entries by UTC date (`<prefix>-day-YYYY-MM-DD`).
- **`turn`:** Gives each entry its own thread (`<prefix>-turn-<hash12>`).

Additional filtering rules:

- Strips `Prompted `, `Branched `, `Live Prompt `, `Searched for `, and
  `Asked ` prefixes.
- Skips empty housekeeping events (`Gave feedback`, `Cleared previous feedback`,
  `Used Gemini Apps`, `Used an Assistant feature`, `Used AI Mode`,
  `Attached Unknown name`, bare `Searched with Google Lens`) and automated
  `CONDITION_NOT_MET` no-op runs while preserving substantive replies.
- Attaches real Gemini Canvas documents as assistant messages (`[Canvas: <title>]`)
  and separates user-attached files from Gemini-generated outputs
  (`[Generated: <file>]`).
- Chains `parent` sequentially with strictly monotonic `+1ms` timestamps on ties.

## State database and logs

- **State DB default:** `%LOCALAPPDATA%\atuin-gemini-ingestor\state.db` on
  Windows, `~/.local/share/atuin-gemini-ingestor/state.db` on POSIX. Override
  with `--state-db` or `ATUIN_GEMINI_STATE_DB`.
  - `processed_archives`: archive path, SHA-256, size, mtime, counts, `status`
    (`complete` or `partial`).
  - `pushed_entries`: content hash of each pushed turn.
  - `pushed_sources`: parser-independent key so formatter tweaks do not re-push
    unchanged entries from cumulative Takeout archives, while expanded AI Mode
    conversations still re-push.
  - `thread_heads`: last message ID and timestamp per thread for cross-archive
    `parent` chaining.
- **Logs default:** `<state-db-dir>/logs/ingest.log` (rotating, 2 MiB x 5
  backups). Override with `--log-dir` / `ATUIN_GEMINI_LOG_DIR`, or disable with
  `--no-log-file`.
- **Re-running:** pass `--force` to re-inspect completed archives, or
  `--force --repush` to ignore local dedup and rely on Atuin's message ID dedup.
- **Partial failures & mid-sync zips:** failed thread pushes stay unmarked and
  record the archive as `partial` for retry. Unreadable zips in watch mode log a
  WARNING and remain unmarked.

## Scheduling

### Windows Task Scheduler

`register_task.ps1` registers a hidden, non-elevated task (`AtuinGeminiIngest`)
running through `run_hidden.vbs` with no console flash:

```powershell
# Preview without changing Task Scheduler
pwsh -File tools\atuin\gemini-takeout\register_task.ps1 -WhatIf

# Register weekly (Sunday 09:00) plus at logon
pwsh -File tools\atuin\gemini-takeout\register_task.ps1 `
  -WatchDir "C:\Users\you\Takeout"

# Remove task
pwsh -File tools\atuin\gemini-takeout\register_task.ps1 -Unregister
```

### Linux / macOS (cron)

```cron
0 9 * * 0 uv run --script /path/to/import_gemini_threads.py --watch-dir "$HOME/Takeout"
```

## Tests

```bash
python3 -m unittest discover -s tools/atuin/gemini-takeout -v
```
