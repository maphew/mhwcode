# import_gemini_threads.py

Atuin `threads` is a great way to store and search conversations across the AI
tools I use, except it captures Gemini CLI and Antigravity natively and misses
the Gemini web/mobile app. I often couldn't remember which Gemini surface held
that one conversation twisting at the edges of my thought.

There is no API for Gemini app chat history, so this script bridges the gap
using Google Takeout:

1. Schedule Google Takeout to export your Gemini and AI Mode activity to Google
   Drive every 1 month for a year (the most frequent schedule Google allows).
2. Run this script against the downloaded `takeout-*.zip` folder (or a single
   zip / `MyActivity.json` file).
3. It extracts conversations, converts responses to Markdown, skips anything
   already imported, and pushes new turns via `atuin threads push`.

> **Heads up:** Keep an eye on
> [atuinsh/atuin#4983](https://github.com/atuinsh/atuin/pull/4983)
> (`feat(threads): import Gemini app conversations from a Google Takeout`),
> which will likely supersede this script if merged.

## Requirements

- **Python 3.11+** (standard library only, no third-party packages; runs with
  `python3` or [`uv`](https://docs.astral.sh/uv/))
- **[Atuin](https://atuin.sh/)** with a running daemon (`atuin daemon status`)
  when importing (tested with `atuin 18.27.0`)

## Google Takeout setup

In [Google Takeout](https://takeout.google.com/), deselect all, select
**My Activity**, filter it to **Gemini Apps** (and optionally **AI Mode**), and
change the activity records format to **JSON**:

| Export | What happens |
| --- | --- |
| `My Activity -> Gemini Apps` | Imported as `gemini-app-*` threads |
| `My Activity -> AI Mode` | Imported as `gemini-ai-mode-*` threads |
| `Gemini` (Gems, Skills, Actions) | Ignored (contains no chat history) |
| `Gemini in Workspace` | Not supported yet |

Sync or save the resulting `takeout-*.zip` archives to `~/Takeout` (override
with `--watch-dir` or `ATUIN_GEMINI_WATCH_DIR`).

## Quick start

```bash
# Preview what would be imported (touches neither Atuin nor local state)
uv run --script import_gemini_threads.py --file path/to/takeout.zip --dry-run

# Test-import a single entry
uv run --script import_gemini_threads.py --file path/to/takeout.zip --limit 1 -v

# Import everything new from ~/Takeout
uv run --script import_gemini_threads.py -v

# Check archive and import counts without touching Atuin
uv run --script import_gemini_threads.py --status
```

You can also run it directly with `python3 import_gemini_threads.py`, or put it
on your `PATH` with [`uvs`](https://github.com/maphew/uvs):

```bash
uvs install import_gemini_threads.py
import-gemini-threads --status
```

## Good to know

- **Safe to re-run:** Tracks processed archives and imported turns in a local
  SQLite database (`%LOCALAPPDATA%\atuin-gemini-ingestor\state.db` on Windows,
  `~/.local/share/atuin-gemini-ingestor/state.db` on macOS/Linux). Overlapping
  Takeout exports only push new turns, and a missing watch folder exits cleanly.
- **How threads appear in Atuin:** Atuin does not yet have a dedicated `gemini`
  harness, so pushes default to `--harness antigravity` with `gemini-app-*` and
  `gemini-ai-mode-*` session IDs so you can still tell them apart. Override with
  `--harness`.
- **Conversation grouping:** Defaults to `--grouping auto` (groups by
  conversation URL when present, by day for Gemini Apps entries without a URL,
  and per conversation for AI Mode). Use `--grouping day` or `--grouping turn`
  to override.
- **Useful flags:** `--sources {all,gemini-apps,ai-mode}`, `--mark-seen`
  (record existing archives as already imported without pushing), `--json`
  (machine-readable summary on stdout), `--force` / `--repush` (re-scan or
  re-push). Run `--help` for all options.

## Optional scheduling

**Windows Task Scheduler** (`register_task.ps1` runs hidden via
`run_hidden.vbs`, no elevation needed):

```powershell
pwsh -File register_task.ps1 -WhatIf                        # preview
pwsh -File register_task.ps1 -WatchDir "C:\Users\you\Takeout"
pwsh -File register_task.ps1 -Unregister                    # remove
```

**Linux / macOS (cron):**

```cron
0 9 * * 0 uv run --script /path/to/import_gemini_threads.py --watch-dir "$HOME/Takeout"
```

## Notes

- **Tests:** `python3 -m unittest test_import_gemini_threads.py -v`
- **Swamp:** A wrapper behavior is available as `@maphew/atuin/gemini-takeout`
  in [maphew/swamp-extensions](https://github.com/maphew/swamp-extensions).
- **License:** MIT
