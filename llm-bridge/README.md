# llm-bridge

A "Human-as-MCP" file-system bridge via clipboard for working with web AI chats inside local Git repositories.

Instead of manually picking and copying files back and forth, `llm` lets the web AI request files as context, do
searches, and other things that a desktop agent would be able to do.

## Usage

1. `llm init`: provides the following to the LLM, by putting it on your clipboard
    * Files on clipboard, if there are any
    * A system prompt to help the LLM understand these tools
    * Root AGENTS.md if it exists
    * File tree
2. `llm context`: The llm may ask for context, or you can give it.
    * The llm may ask for a list of files, you can copy this list and run `llm context`, and it will provide the file
      contents
    * To choose yourself which files to provide, copy the files/folders to clipboard, then run `llm context`.
    * The llm can also ask to run `grep`, get git status, get a log of commits, and the llm can use wildcards, such as
      `folder/*.toml`. The llm can also ask for a slice of a file: `file.md:1-60`. All of these things can be put in the
      same codeblock that you can copy from the web UI, then run `llm context` and it will put the result of all file
      contents and queries in the clipboard response.
3. `llm apply`: Let the LLM apply file edits
    * It can
        * replace the whole file
        * create a new file
        * patch an existing file with a diff
    * Warns if your git working tree already has uncommitted changes
    * The whole llm message must be copied for this if you want to apply all edits at once

---

## Requirements & Setup

- Python 3.14+ (managed automatically by `uv`)
- [uv](https://docs.astral.sh/uv/)
- `git`
- `ripgrep`: `winget install BurntSushi.ripgrep.MSVC` — used for `grep` if available, otherwise `git grep` is used
- `just` (optional, for development tasks in `justfile`)

### 1. Put `llm` on your `PATH`

In the llm-bridge folder:

```powershell
uv tool install -e .
```

---

## Commands

Global options (can be passed before the subcommand):

- `-C, --dir <path>` — Run against a different repository directory (default: `.`)
- `--max-kb <N>` — Skip full contents of files larger than `N` KB (default: `250`)

### `llm init` (alias: `i`)

Builds starter context for a new AI chat: protocol instructions + root `AGENTS.md` + repo tree with line counts +
optional seed files.

```powershell
llm init                        # Protocol + AGENTS.md + tree (+ clipboard FileDropList if any)
llm i -d                        # Also include uncommitted git diff
llm i src/main.py src/core/     # Also seed specific files or directories
llm i --depth 3                 # Collapse tree beyond depth 3 for very large repos
llm i --no-agents --no-protocol # Omit AGENTS.md or protocol header
```

### `llm context` (aliases: `c`, `ctx`)

Reads requests from the clipboard (either an Explorer/IDE `FileDropList` on Windows or an AI-generated request list) or
from CLI arguments, and writes formatted markdown back to the clipboard. If clipboard text contains closed markdown code
fences, `llm context` automatically extracts request lines from inside the fences and ignores surrounding prose.

```powershell
llm c                           # Process clipboard FileDropList or AI request text
llm c src/app.py src/models/    # Grab specific paths directly from CLI
```

Supported lines in AI/clipboard request text:

- `path/to/file.ext` — full file
- `path/to/file.ext:100-220` — 1-based line range (ideal for large files)
- `path/to/file.ext:140` — ±25 lines around line 140
- `path/to/dir/` — all tracked/non-ignored files in a directory
- `src/**/routes/*.rs` — glob expansion (`**` matches zero or more directories)
- `grep: <pattern>` (alias: `search:`) — search via `rg` or `git grep` respecting `.llmignore`, falling back to literal
  search on invalid regex patterns (capped at 60 matches)
- `diff:` / `diff: staged` (or `cached`) / `diff: main` — git diff
- `log:` / `log: 15` — recent `git log --oneline --decorate` (1–50, default 10)
- `tree:` / `tree: subdir` — repo or subdirectory tree
- `status:` — `git status --short`

> Note: AI request lists read from clipboard text are confined to the repository root (path traversal is blocked),
> whereas explicit CLI arguments and Windows `FileDropList` items may target paths outside the repo.

### `llm apply` (alias: `a`)

Parses AI markdown code blocks from the clipboard (or a file / stdin) and applies **both** `SEARCH/REPLACE` hunks and
full-file rewrites safely inside the repo.

```powershell
llm a                           # Parse clipboard and prompt before writing
llm a -n                        # Dry run (parse and show summary table only)
llm a -y                        # Apply selected changes without prompting
llm a --no-warnings             # Deselect WARN_PARTIAL blocks automatically
llm a response.md               # Read from a file (or '-' for stdin)
llm a -v                        # Also show skipped non-file blocks (e.g. bash commands)
```

Interactive prompt options:

- **`Y` / Enter** — Apply all selected files
- **`o`** — Apply only non-warning files (skips `WARN_PARTIAL` blocks)
- **`s`** — Select/deselect by index (`1,2,4-6`, or `!3` / `-3` to exclude)
- **`e`** — Copy a structured error report to the clipboard when any `PATCH_FAIL`, `AMBIGUOUS`, `TRUNCATED`, or `UNSAFE`
  block has error details, so you can paste it back to the AI to self-correct
- **`n`** / **`q`** — Cancel without writing

---

### Quick Standalone Helpers

Copy formatted outputs straight to the clipboard without crafting a request block:

```powershell
llm grep "SomeSymbol"           # alias: g (optional scope: llm g "pattern" src/)
llm diff                        # alias: d (optional target: llm d staged | llm d main)
llm log 15                      # Recent commits (default: 10)
llm tree src/                   # alias: t (optional --depth N)
```

---

## Ignores & Repo Customization

- **`AGENTS.md`**: Automatically included on `llm init` if present in the working directory root.
- **`.gitignore`**: Always respected via `git ls-files`.
- **`.llmignore`**: Optional file in your repo root using gitignore-style patterns (one per line, including rooted
  patterns like `/src/generated/`) to exclude extra files/folders from the tree, file contents, and `grep` results.
- **Built-in skips**: Binary files (detected via extension or NUL-byte sniffing), lockfiles, images/fonts, and files
  over `--max-kb` (250 KB) are annotated in the tree and stubbed with `[SKIPPED]` notices if requested.

---

## Tips

- **Copy the full AI response for `llm apply`**: Clicking Copy on a single code block omits the `### File:` header and
  fences. Use the web UI's message-level Copy button so multi-file edits and headers are preserved (on Windows,
  `llm apply` also falls back to clipboard `HTML Format` if plain text stripped fences, and wraps unfenced
  `SEARCH/REPLACE` blocks).
- **Safe & predictable patching**: `llm apply` matches `SEARCH/REPLACE` blocks at full-line boundaries (falling back to
  trailing-whitespace-normalized line matching), supports cumulative patches to the same file, ignores nested
  `SEARCH/REPLACE` examples inside `.md` full-file blocks, prevents `diff`/shell blocks from accidentally overwriting
  source files, and refuses to patch binary or non-UTF-8 files.
- **Review changes in Git / your IDE**: `llm apply` keeps path traversal, directory targets, and `.git/` writes blocked,
  preserves CRLF/LF line endings, and flags truncated or suspiciously shrunk full-file overwrites—leaving final diff
  review to your IDE or `git diff`.
- **Platform notes**: Core clipboard text features work cross-platform via `pyperclip`; Explorer/IDE `FileDropList`
  (`CF_HDROP`) and clipboard `HTML Format` (`CF_HTML`) fallback are Windows-only.

---

## Development & Quality Checks

From the `llm-bridge` directory, using [`just`](https://github.com/casey/just) (see `justfile`):

```powershell
just install                    # Install `llm` globally in editable mode
just check                      # Run format check, ruff lint, ty, deptry, and pytest with branch coverage
just test                       # Run pytest (accepts extra flags, e.g. `just test -k apply`)
just fix                        # Auto-format and fix safe ruff lint issues
```

Or run the underlying `uv` commands directly:

```powershell
uv sync
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run deptry .
uv run pytest --cov
```
