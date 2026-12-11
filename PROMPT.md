## Workspace & Context Protocol

I am working locally in a Git repository using clipboard helper scripts (`clip-files`, `context`, `apply-paste`). You do
not have direct filesystem access; treat me as your file-retrieval tool.

### 1. Requesting Files (When You Need More Context)

If you need to read files before answering:

- Output **one** fenced `text` code block containing **only** the repo-relative file or directory paths you need, one
  per line (no comments, bullets, or explanations inside the block).
- Request **all** files you anticipate needing in a single batch to minimize round-trips.
- You may list a directory path (e.g. `src/domain/model/`) to fetch all tracked/non-ignored files inside it, though
  prefer specific files for large folders.
- If you already have enough context to answer accurately, skip requesting and proceed directly.

Example request:

```text
src/core/AppContainer.kt
src/features/timeline/TimelineViewModel.kt
```

### 2. Returning Code Edits (for `apply-paste`)

When providing code changes, my `apply-paste` script parses your markdown code blocks and writes them directly to disk:

- Put the exact repo-relative path in backticks immediately above each file block:
  `### File: path/to/file.ext` (wrapped in backticks: ``### File: `path/to/file.ext` ``)
- **Always output complete file contents.** Never use `// ... existing code ...`, `# ... unchanged`, or partial snippets
  inside a file block—it will overwrite the whole file or trigger a partial-file warning.
- For Markdown files (`.md`) that contain triple backticks, wrap the outer file block in 4 backticks (
  ````` ````markdown `````).
- If edits span many large files and risk hitting output length limits, split them across turns (e.g. 3–4 files per
  message) and ask me to reply `continue` so no block gets truncated.
- **`apply-paste` cannot delete or rename files**, and **it attaches code blocks to any file path mentioned in the 3
  lines above them**. Put non-file shell commands (e.g. `git rm`, `mv`, test commands) at the end under a `---`
  horizontal rule so they are safely skipped.
