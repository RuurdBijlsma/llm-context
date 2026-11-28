# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pyperclip>=1.9.0",
#     "rich>=13.9.0",
# ]
# ///
"""
Parse AI markdown responses (clipboard, file, or stdin) and safely write
fenced code blocks to their target paths inside the current project.
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pyperclip
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

console = Console()

FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
QUOTED_ATTR_RE = re.compile(r"""(?:file|path|title)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
UNQUOTED_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\.-])"
    r"((?:\.{0,2}[/\\])?(?:[A-Za-z0-9_.\-]+[/\\])+[A-Za-z0-9_.\-]+)"
    r"(?![A-Za-z0-9_:/\\.-])"
)
COMMENT_PREFIX_RE = re.compile(
    r"^\s*(?://+|#+|--+|/\*+|\*|<!--)\s*(.+?)(?:\s*\*/|\s*-->)?\s*$"
)
ARROW_SPLIT_RE = re.compile(r"(?:->|→)")

EXTENSIONLESS_NAMES = {
    "Dockerfile",
    "Makefile",
    "Jenkinsfile",
    "Procfile",
    "Rakefile",
    "Gemfile",
    "Vagrantfile",
    "CMakeLists.txt",
    ".gitignore",
    ".gitattributes",
    ".editorconfig",
    ".env.example",
}

PARTIAL_MARKERS = (
    re.compile(r"^\s*(?://|#|/\*|\*|<!--)\s*\.{3}\s*(?:existing|unchanged|rest|more|omitted|snip)", re.I),
    re.compile(r"^\s*(?://|#)\s*(?:existing code|rest of (?:the )?file|unchanged)", re.I),
    re.compile(r"^\s*(?://|#)\s*\.{3}\s*$"),
    re.compile(r"^\s*/\*\s*\.{3}\s*\*/\s*$"),
)

IGNORED_DIRS = {
    ".git",
    ".gradle",
    ".idea",
    ".venv",
    "venv",
    "node_modules",
    "build",
    "dist",
    "target",
    "__pycache__",
}


@dataclass
class ParsedBlock:
    index: int
    raw_path: str | None
    resolved_path: Path | None
    rel_display: str
    language: str
    content: str
    truncated: bool
    status: str  # NEW, UPDATE, SAME, WARN_PARTIAL, TRUNCATED, NO_PATH, AMBIGUOUS, UNSAFE
    note: str = ""
    old_content: str = ""
    line_ending: str = "\n"
    added_lines: int = 0
    removed_lines: int = 0
    selected: bool = False


def run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return None


def collect_repo_files(root: Path) -> dict[str, list[Path]]:
    """Map filename -> list of relative paths for resolving directory-less names."""
    by_name: dict[str, list[Path]] = {}
    git_res = run_git(["ls-files", "--cached", "--others", "--exclude-standard"], root)
    if git_res is not None and git_res.returncode == 0:
        for line in git_res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            rel = Path(line)
            by_name.setdefault(rel.name, []).append(rel)
        return by_name

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS]
        base = Path(dirpath).relative_to(root)
        for name in filenames:
            rel = base / name
            by_name.setdefault(name, []).append(rel)
    return by_name


def clean_candidate(raw: str) -> str | None:
    s = raw.strip().strip("`'\"*()[]{}").rstrip(".,:;!?")
    if not s or len(s) > 240:
        return None
    if any(proto in s.lower() for proto in ("http://", "https://", "mailto:", "file://")):
        return None
    if any(ch in s for ch in ("<", ">", "|", "?", "*", "\n", "\r")):
        return None
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    if " " in s:
        return None

    name = s.rsplit("/", 1)[-1]
    if not name or name in {".", ".."}:
        return None

    has_slash = "/" in s
    has_ext = "." in name and not name.endswith(".") and len(name.rsplit(".", 1)[-1]) <= 12
    is_known_name = name in EXTENSIONLESS_NAMES

    if has_slash and (has_ext or is_known_name):
        return s
    if not has_slash and (has_ext or is_known_name):
        # Filename-only candidate; caller will check if it resolves uniquely in repo.
        return s
    return None


def extract_path_from_line(line: str) -> str | None:
    # Handle "old.kt -> new.kt" by inspecting the target side first.
    if ARROW_SPLIT_RE.search(line):
        right = ARROW_SPLIT_RE.split(line)[-1]
        found = extract_path_from_line(right)
        if found:
            return found

    # 1. Prefer backtick-wrapped paths: e.g. ### New File: `app/src/.../Foo.kt`
    backtick_candidates = [
        c for span in BACKTICK_SPAN_RE.findall(line) if (c := clean_candidate(span)) is not None
    ]
    for c in backtick_candidates:
        if "/" in c:
            return c
    if backtick_candidates:
        return backtick_candidates[0]

    # 2. Unquoted path with directory separator: e.g. File: app/src/Foo.kt
    for m in UNQUOTED_PATH_RE.findall(line):
        c = clean_candidate(m)
        if c:
            return c

    # 3. Trailing colon label with bare filename: e.g. "File: Foo.kt"
    if ":" in line:
        after_colon = line.split(":", 1)[1].strip().split()
        if len(after_colon) == 1:
            c = clean_candidate(after_colon[0])
            if c:
                return c

    return None


def extract_path_for_block(
        info_string: str,
        preceding_lines: list[str],
        content_lines: list[str],
) -> str | None:
    # 1. Fence info string: ```kotlin:app/src/Foo.kt or ```ts title="src/app.ts"
    attr_match = QUOTED_ATTR_RE.search(info_string)
    if attr_match:
        c = clean_candidate(attr_match.group(1))
        if c:
            return c

    if ":" in info_string:
        _, maybe_path = info_string.split(":", 1)
        c = clean_candidate(maybe_path.strip().split()[0] if maybe_path.strip() else "")
        if c and "/" in c:
            return c

    for token in info_string.strip().split()[1:]:
        c = clean_candidate(token)
        if c and "/" in c:
            return c

    # 2. Preceding prose lines (closest non-empty lines first, up to 3 non-empty lines)
    checked_non_empty = 0
    for line in reversed(preceding_lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped in {"---", "***", "___"}:
            break
        found = extract_path_from_line(stripped)
        if found:
            return found
        checked_non_empty += 1
        if checked_non_empty >= 3:
            break

    # 3. First non-empty line inside the code block as a comment: e.g. // app/src/Foo.kt
    for line in content_lines[:2]:
        if not line.strip():
            continue
        m = COMMENT_PREFIX_RE.match(line)
        if m:
            c = clean_candidate(m.group(1))
            if c and "/" in c:
                return c
        break

    return None


def parse_markdown_blocks(text: str) -> list[tuple[str, list[str], list[str], bool]]:
    """
    Return list of (info_string, preceding_lines, content_lines, is_truncated).
    Tracks CommonMark fence chars/lengths so nested ``` inside ```` blocks work.
    """
    lines = text.splitlines()
    blocks: list[tuple[str, list[str], list[str], bool]] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    info_string = ""
    preceding_lines: list[str] = []
    content_lines: list[str] = []
    prose_since_last_block: list[str] = []

    for line in lines:
        if not in_fence:
            m = FENCE_OPEN_RE.match(line)
            if m:
                fence = m.group(1)
                fence_char = fence[0]
                fence_len = len(fence)
                info_string = m.group(2).strip()
                # CommonMark forbids backticks in info string for backtick fences
                if fence_char == "`" and "`" in info_string:
                    prose_since_last_block.append(line)
                    continue
                in_fence = True
                preceding_lines = prose_since_last_block[-6:]
                content_lines = []
            else:
                prose_since_last_block.append(line)
        else:
            stripped = line.lstrip(" ")
            indent = len(line) - len(stripped)
            if (
                    indent <= 3
                    and stripped.startswith(fence_char * fence_len)
                    and set(stripped.rstrip()) == {fence_char}
            ):
                blocks.append((info_string, preceding_lines, content_lines, False))
                in_fence = False
                prose_since_last_block = []
            else:
                content_lines.append(line)

    if in_fence:
        blocks.append((info_string, preceding_lines, content_lines, True))

    return blocks


def detect_line_ending(raw_bytes: bytes) -> str:
    crlf = raw_bytes.count(b"\r\n")
    lf = raw_bytes.count(b"\n") - crlf
    return "\r\n" if crlf > lf else "\n"


def has_partial_markers(content: str) -> bool:
    for line in content.splitlines():
        if any(pat.match(line) for pat in PARTIAL_MARKERS):
            return True
    return False


def build_plan(text: str, root: Path) -> list[ParsedBlock]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_blocks = parse_markdown_blocks(normalized)
    repo_index = collect_repo_files(root)

    seen_paths: dict[Path, int] = {}
    plan: list[ParsedBlock] = []

    for idx, (info, preceding, content_lines, truncated) in enumerate(raw_blocks, start=1):
        language = info.split()[0].split(":")[0] if info else ""
        raw_path = extract_path_for_block(info, preceding, content_lines)
        body = ("\n".join(content_lines) + "\n") if content_lines else ""

        if truncated:
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=None,
                    rel_display=raw_path or "<unknown>",
                    language=language,
                    content=body,
                    truncated=True,
                    status="TRUNCATED",
                    note="Unclosed code fence (AI output cut off)",
                    selected=False,
                )
            )
            continue

        if raw_path is None:
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=None,
                    resolved_path=None,
                    rel_display="<no file path>",
                    language=language,
                    content=body,
                    truncated=False,
                    status="NO_PATH",
                    note=f"{len(content_lines)} lines; no path header found",
                    selected=False,
                )
            )
            continue

        note_parts: list[str] = []
        rel_candidate: Path | None = None

        if "/" not in raw_path:
            matches = repo_index.get(raw_path, [])
            if len(matches) == 1:
                rel_candidate = matches[0]
                note_parts.append("resolved from repo")
            elif len(matches) > 1:
                plan.append(
                    ParsedBlock(
                        index=idx,
                        raw_path=raw_path,
                        resolved_path=None,
                        rel_display=raw_path,
                        language=language,
                        content=body,
                        truncated=False,
                        status="AMBIGUOUS",
                        note=f"Matches {len(matches)} files in repo",
                        selected=False,
                    )
                )
                continue
            else:
                plan.append(
                    ParsedBlock(
                        index=idx,
                        raw_path=raw_path,
                        resolved_path=None,
                        rel_display=raw_path,
                        language=language,
                        content=body,
                        truncated=False,
                        status="AMBIGUOUS",
                        note="No directory given and not found in repo",
                        selected=False,
                    )
                )
                continue
        else:
            rel_candidate = Path(raw_path)

        # Safety check: keep target strictly inside root and never inside .git
        try:
            target = (root / rel_candidate).resolve()
            rel_from_root = target.relative_to(root)
        except ValueError:
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=None,
                    rel_display=raw_path,
                    language=language,
                    content=body,
                    truncated=False,
                    status="UNSAFE",
                    note="Path escapes target directory",
                    selected=False,
                )
            )
            continue

        if ".git" in rel_from_root.parts:
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=None,
                    rel_display=rel_from_root.as_posix(),
                    language=language,
                    content=body,
                    truncated=False,
                    status="UNSAFE",
                    note="Refusing to write inside .git",
                    selected=False,
                )
            )
            continue

        if target in seen_paths:
            prev_idx = seen_paths[target]
            note_parts.append(f"overwrites #{prev_idx} in same paste")
            for prev in plan:
                if prev.index == prev_idx:
                    prev.selected = False
                    prev.note = (prev.note + "; superseded by #" + str(idx)).lstrip("; ")
        seen_paths[target] = idx

        rel_display = rel_from_root.as_posix()

        if not target.exists():
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=target,
                    rel_display=rel_display,
                    language=language,
                    content=body,
                    truncated=False,
                    status="NEW",
                    note=", ".join(note_parts),
                    line_ending="\n",
                    added_lines=len(content_lines),
                    selected=True,
                )
            )
            continue

        raw_existing = target.read_bytes()
        existing_le = detect_line_ending(raw_existing)
        existing_norm = raw_existing.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")

        if existing_norm == body:
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=target,
                    rel_display=rel_display,
                    language=language,
                    content=body,
                    truncated=False,
                    status="SAME",
                    note="Identical to disk",
                    old_content=existing_norm,
                    line_ending=existing_le,
                    selected=False,
                )
            )
            continue

        old_lines = existing_norm.splitlines()
        new_lines = body.splitlines()
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
        added = sum(j2 - j1 for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag in {"insert", "replace"})
        removed = sum(i2 - i1 for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag in {"delete", "replace"})

        partial_reasons: list[str] = []
        if has_partial_markers(body):
            partial_reasons.append("contains '... existing' placeholder")
        if len(old_lines) > 30 and len(new_lines) < len(old_lines) * 0.35:
            partial_reasons.append(f"shrank {len(old_lines)}->{len(new_lines)} lines")

        status = "WARN_PARTIAL" if partial_reasons else "UPDATE"
        if partial_reasons:
            note_parts.extend(partial_reasons)

        plan.append(
            ParsedBlock(
                index=idx,
                raw_path=raw_path,
                resolved_path=target,
                rel_display=rel_display,
                language=language,
                content=body,
                truncated=False,
                status=status,
                note=", ".join(note_parts),
                old_content=existing_norm,
                line_ending=existing_le,
                added_lines=added,
                removed_lines=removed,
                selected=True,
            )
        )

    return plan


def render_table(plan: list[ParsedBlock], show_no_path: bool = False) -> None:
    table = Table(show_header=True, header_style="bold", box=None, pad_edge=False)
    table.add_column("#", style="dim", justify="right", width=3)
    table.add_column("Use", justify="center", width=3)
    table.add_column("Status", width=12)
    table.add_column("File")
    table.add_column("Lines / Δ", justify="right")
    table.add_column("Notes", style="dim")

    status_styles = {
        "NEW": "[bold green]NEW[/]",
        "UPDATE": "[bold cyan]UPDATE[/]",
        "SAME": "[dim]SAME[/]",
        "WARN_PARTIAL": "[bold yellow]PARTIAL?[/]",
        "TRUNCATED": "[bold red]TRUNCATED[/]",
        "NO_PATH": "[dim]SKIPPED[/]",
        "AMBIGUOUS": "[yellow]AMBIGUOUS[/]",
        "UNSAFE": "[bold red]UNSAFE[/]",
    }

    skipped_no_path = 0
    for item in plan:
        if item.status == "NO_PATH" and not show_no_path:
            skipped_no_path += 1
            continue

        use_mark = "[green]x[/]" if item.selected else "[dim]-[/]"
        if item.status == "NEW":
            delta = f"[green]+{item.added_lines}[/]"
        elif item.status in {"UPDATE", "WARN_PARTIAL"}:
            delta = f"[green]+{item.added_lines}[/] [red]-{item.removed_lines}[/]"
        else:
            delta = str(len(item.content.splitlines()))

        table.add_row(
            str(item.index),
            use_mark,
            status_styles.get(item.status, item.status),
            item.rel_display,
            delta,
            item.note,
        )

    console.print(table)
    if skipped_no_path:
        console.print(
            f"[dim]Ignored {skipped_no_path} unattached code block(s) with no file path (use --verbose to list).[/]"
        )


def print_diffs(plan: list[ParsedBlock]) -> None:
    updates = [b for b in plan if b.selected and b.status in {"UPDATE", "WARN_PARTIAL"}]
    if not updates:
        console.print("[dim]No selected existing files have diffs to show (only new files).[/]")
        return

    for item in updates:
        diff_text = "".join(
            difflib.unified_diff(
                item.old_content.splitlines(keepends=True),
                item.content.splitlines(keepends=True),
                fromfile=f"a/{item.rel_display}",
                tofile=f"b/{item.rel_display}",
                n=3,
            )
        )
        if diff_text:
            console.print(Panel(Syntax(diff_text, "diff", theme="ansi_dark"), title=item.rel_display))


def apply_selection_command(plan: list[ParsedBlock], expr: str) -> None:
    """
    Toggle/set selection by index expression:
      '1,2,5-7' -> select only these writable items
      '!3,4'    -> deselect items 3 and 4
    """
    expr = expr.strip()
    if not expr:
        return
    exclude_mode = expr.startswith("!") or expr.startswith("-")
    raw = expr[1:] if exclude_mode else expr

    chosen: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            chosen.update(range(int(a), int(b) + 1))
        else:
            chosen.add(int(part))

    writable = {"NEW", "UPDATE", "WARN_PARTIAL"}
    for item in plan:
        if item.status not in writable or item.resolved_path is None:
            continue
        if exclude_mode:
            if item.index in chosen:
                item.selected = False
        else:
            item.selected = item.index in chosen


def write_selected(plan: list[ParsedBlock], include_warnings: bool = True) -> tuple[int, int, int]:
    created = 0
    updated = 0
    skipped_warnings = 0
    for item in plan:
        if not item.selected or item.resolved_path is None:
            continue
        if not include_warnings and item.status == "WARN_PARTIAL":
            skipped_warnings += 1
            continue
        item.resolved_path.parent.mkdir(parents=True, exist_ok=True)
        out_text = item.content.replace("\n", item.line_ending)
        item.resolved_path.write_bytes(out_text.encode("utf-8"))
        if item.status == "NEW":
            created += 1
        else:
            updated += 1
    return created, updated, skipped_warnings


def read_input(source: str | None) -> str:
    if source == "-":
        return sys.stdin.read()
    if source is not None:
        return Path(source).read_text(encoding="utf-8", errors="replace")
    return pyperclip.paste() or ""


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="ai-apply",
        description="Extract file code blocks from AI markdown output and apply them locally.",
    )
    parser.add_argument(
        "source",
        nargs="?",
        default=None,
        help="Optional markdown file path, or '-' for stdin. Defaults to clipboard.",
    )
    parser.add_argument(
        "-C",
        "--dir",
        default=".",
        help="Target repository/root directory (default: current directory).",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Parse and show summary without writing anything.",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Apply selected files (including warnings) without prompting.",
    )
    parser.add_argument(
        "--no-warnings",
        action="store_true",
        help="Exclude WARN_PARTIAL blocks (use with --yes or as initial selection).",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show skipped unattached code blocks in the table.",
    )
    args = parser.parse_args()

    root = Path(args.dir).resolve()
    if not root.is_dir():
        console.print(f"[red]Target directory does not exist:[/] {root}")
        return 1

    git_status = run_git(["status", "--porcelain"], root)
    if git_status is not None and git_status.returncode == 0 and git_status.stdout.strip():
        console.print("[yellow]Notice: git working tree already has uncommitted changes.[/]")

    raw_text = read_input(args.source)
    if not raw_text.strip():
        console.print("[yellow]Clipboard/input is empty.[/]")
        return 1

    plan = build_plan(raw_text, root)
    if not plan:
        console.print("[yellow]No markdown code blocks (``` ... ```) found in input.[/]")
        return 1

    if args.no_warnings:
        for item in plan:
            if item.status == "WARN_PARTIAL":
                item.selected = False

    render_table(plan, show_no_path=args.verbose)

    truncated_items = [b for b in plan if b.status == "TRUNCATED"]
    if truncated_items:
        console.print(
            f"[bold red]Warning:[/] {len(truncated_items)} block(s) were truncated before closing ``` and will NOT be written."
        )

    writable_any = any(b.status in {"NEW", "UPDATE", "WARN_PARTIAL"} for b in plan)
    if not writable_any:
        console.print("[dim]Nothing to write.[/]")
        return 0

    if args.dry_run:
        return 0

    if args.yes:
        selected_count = sum(1 for b in plan if b.selected)
        if selected_count == 0:
            console.print("[dim]No files selected to write.[/]")
            return 0
        created, updated, _ = write_selected(plan, include_warnings=not args.no_warnings)
        console.print(f"[bold green]Done:[/] {created} created, {updated} updated.")
        return 0

    while True:
        selected_count = sum(1 for b in plan if b.selected)
        selected_warnings = sum(1 for b in plan if b.selected and b.status == "WARN_PARTIAL")
        non_warning_selected = selected_count - selected_warnings

        warn_suffix = f" [yellow](incl. {selected_warnings} warning)[/]" if selected_warnings else ""
        prompt = f"\n[bold]Apply {selected_count} selected file(s){warn_suffix}?[/] \\[Y]es"
        if selected_warnings:
            prompt += " / \\[o]nly non-warnings"
        prompt += " / \\[d]iff / \\[s]elect / \\[n]o: "

        choice = console.input(prompt).strip().lower()
        if choice in {"n", "no", "q", "quit"}:
            console.print("[dim]Cancelled. No files written.[/]")
            return 0
        if choice in {"", "y", "yes"}:
            if selected_count == 0:
                console.print("[yellow]Nothing selected. Use \\[s]elect or \\[n]o to cancel.[/]")
                continue
            created, updated, _ = write_selected(plan, include_warnings=True)
            console.print(
                f"[bold green]Done:[/] {created} created, {updated} updated. Run [bold]git status[/] / [bold]git diff[/] to inspect."
            )
            return 0
        if choice in {"o", "only"} and selected_warnings:
            if non_warning_selected == 0:
                console.print("[yellow]No non-warning files selected. Use \\[s]elect or \\[n]o to cancel.[/]")
                continue
            created, updated, skipped_w = write_selected(plan, include_warnings=False)
            console.print(
                f"[bold green]Done:[/] {created} created, {updated} updated ({skipped_w} warning skipped). Run [bold]git status[/] / [bold]git diff[/] to inspect."
            )
            return 0
        if choice in {"d", "diff"}:
            print_diffs(plan)
            continue
        if choice in {"s", "select"}:
            expr = console.input("Enter indices (e.g. '1,2,4-6' or '!3' to exclude): ")
            try:
                apply_selection_command(plan, expr)
                render_table(plan, show_no_path=args.verbose)
            except ValueError:
                console.print("[red]Invalid selection format.[/]")
            continue

        console.print("[dim]Unrecognized option.[/]")


if __name__ == "__main__":
    raise SystemExit(main())