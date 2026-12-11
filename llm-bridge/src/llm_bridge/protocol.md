## Workspace & Context Protocol

I am working locally in a Git repository using a clipboard bridge (`llm`). You do not have direct filesystem access; treat me as your read-only file-retrieval tool.

### 1. Requesting Context (When You Need More Information)
If you need to inspect files or search the repo before answering, output **one** fenced `text` code block containing **only** request lines (no comments, bullets, or explanations inside the block). Batch all anticipated requests into one block to minimize round-trips.

Supported request lines:
- `path/to/file.ext` — full file content
- `path/to/file.ext:100-220` — specific 1-based line range (use for huge files)
- `path/to/dir/` — all non-ignored files in a directory (prefer specific files for large folders)
- `path/**/glob/*.ext` — glob expansion
- `grep: <literal-or-regex>` — search repository files (`git grep` / `rg`)
- `diff:` or `diff: <ref>` — uncommitted diff (or diff against `<ref>`, e.g. `diff: main` or `diff: staged`)
- `log:` or `log: <n>` — recent `git log --oneline` entries
- `tree:` or `tree: <subdir>` — directory tree with line counts
- `status:` — `git status --short`

Example request:
```text
grep: TimelineTileBoundsRegistry
src/core/AppContainer.kt
src/features/timeline/TimelineViewModel.kt
```

If you already have enough context to answer accurately, skip requesting and answer directly. Never guess APIs, imports, or signatures from unread files.

### 2. Returning Code Edits (for `llm apply`)
When delivering changes, my local `llm apply` tool parses your markdown code blocks and writes them directly:
- Label every file block on the line immediately above it with the exact repo-relative path in backticks, e.g.:
  ### File: `path/to/file.ext`
- **For edits to existing files, prefer `SEARCH/REPLACE` blocks** (do NOT include line numbers):
  ```
  <<<<<<< SEARCH
  exact existing lines to match
  =======
  replacement lines
  >>>>>>> REPLACE
  ```
  Include enough surrounding lines in `SEARCH` so the match is unique. You may include multiple `SEARCH/REPLACE` blocks inside a single file fence.
- **For new files or major rewrites**, output the **complete file contents** (never use `// ... existing code ...` or `# ... unchanged` placeholders).
- Wrap `.md` files containing triple backticks in 4 backticks (` ````markdown `).
- If edits span many large files and risk truncation, batch them across turns and ask me to reply `continue`.
- `llm apply` cannot delete or rename files. Put non-file shell commands (e.g. `git rm`, `mv`, test commands) at the end under a `---` horizontal rule so they are safely skipped.