from __future__ import annotations

import fnmatch
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from rich.console import Console

from llm_bridge.clipboard import read_file_drop_list, read_text, write_text
from llm_bridge.protocol import PROTOCOL_PROMPT
from llm_bridge.repo import (
    DEFAULT_ADDITIONAL_IGNORES,
    DEFAULT_CONTENT_ONLY_IGNORES,
    DEFAULT_MAX_CONTENT_BYTES,
    format_file_tree,
    format_size,
    git_exclude_pathspecs,
    inspect_tree_entries,
    is_binary_file,
    list_repo_files,
    load_llmignore,
    matches_patterns,
    run_git,
)

console = Console()

FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
LIST_PREFIX_RE = re.compile(r"^(?:[-*•]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
LINE_RANGE_RE = re.compile(r"^(.+?):(\d+)-(\d+)$")
SINGLE_LINE_RE = re.compile(r"^(.+?):(\d+)$")
DIRECTIVE_RE = re.compile(r"^(?:@?)(grep|search|diff|log|tree|status)\s*:\s*(.*)$", re.IGNORECASE)


@dataclass
class ContextRequest:
    kind: str  # "path", "line_range", "glob", "grep", "diff", "log", "tree", "status"
    raw: str
    arg: str = ""
    start_line: int | None = None
    end_line: int | None = None


def choose_fence(text: str) -> str:
    longest = max((len(m.group(0)) for m in re.finditer(r"`{3,}", text)), default=0)
    return "`" * max(3, longest + 1)


def strip_markdown_decorations(raw_line: str) -> str | None:
    line = raw_line.strip()
    if not line or FENCE_LINE_RE.match(line) or re.match(r"^#+\s", line):
        return None

    line = LIST_PREFIX_RE.sub("", line).strip()
    if line.startswith("**") and line.endswith("**") and len(line) > 4:
        line = line[2:-2].strip()

    # Handle `path/to/file` followed by optional prose comment
    m_bt = re.match(r"^`([^`]+)`(?:\s|$)", line)
    if m_bt:
        line = m_bt.group(1).strip()
    elif len(line) >= 2 and line[0] == line[-1] and line[0] in {'"', "'", "`"}:
        line = line[1:-1].strip()

    return line or None


def parse_request_lines(lines: list[str], root: Path) -> list[ContextRequest]:
    requests: list[ContextRequest] = []
    for raw in lines:
        cleaned = strip_markdown_decorations(raw)
        if not cleaned:
            continue

        m_dir = DIRECTIVE_RE.match(cleaned)
        if m_dir:
            kind = m_dir.group(1).lower()
            if kind == "search":
                kind = "grep"
            requests.append(ContextRequest(kind=kind, raw=cleaned, arg=m_dir.group(2).strip()))
            continue

        # Check literal path first (in case filename has weird chars)
        norm = cleaned.replace("\\", "/").lstrip("./") if not Path(cleaned).is_absolute() else cleaned
        candidate_path = Path(norm) if Path(norm).is_absolute() else (root / norm)
        if candidate_path.exists():
            requests.append(ContextRequest(kind="path", raw=cleaned, arg=norm))
            continue

        # Check :start-end or :line
        m_range = LINE_RANGE_RE.match(cleaned)
        if m_range:
            p_str = m_range.group(1).replace("\\", "/")
            s_ln, e_ln = int(m_range.group(2)), int(m_range.group(3))
            requests.append(
                ContextRequest(
                    kind="line_range",
                    raw=cleaned,
                    arg=p_str,
                    start_line=min(s_ln, e_ln),
                    end_line=max(s_ln, e_ln),
                )
            )
            continue

        m_single = SINGLE_LINE_RE.match(cleaned)
        if m_single:
            p_str = m_single.group(1).replace("\\", "/")
            ln = int(m_single.group(2))
            requests.append(
                ContextRequest(
                    kind="line_range",
                    raw=cleaned,
                    arg=p_str,
                    start_line=max(1, ln - 25),
                    end_line=ln + 25,
                )
            )
            continue

        if any(ch in cleaned for ch in ("*", "?", "[")):
            requests.append(ContextRequest(kind="glob", raw=cleaned, arg=cleaned.replace("\\", "/")))
            continue

        requests.append(ContextRequest(kind="path", raw=cleaned, arg=norm))

    return requests


def format_file_section(
        rel_display: str,
        full_path: Path,
        max_bytes: int,
        content_ignores: tuple[str, ...],
        start_line: int | None = None,
        end_line: int | None = None,
) -> tuple[str | None, str | None]:
    """Return (markdown_section, warning_note)."""
    if not full_path.exists():
        return f"## File: {rel_display} [MISSING]\n\n", f"Missing: {rel_display}"
    if full_path.is_dir():
        return None, None

    if matches_patterns(rel_display, content_ignores):
        return f"## File: {rel_display} [SKIPPED: ignored pattern]\n\n", f"Skipped (ignored): {rel_display}"

    if is_binary_file(full_path):
        size = full_path.stat().st_size
        return f"## File: {rel_display} [SKIPPED: binary file ({format_size(size)})]\n\n", f"Skipped (binary): {rel_display}"

    size = full_path.stat().st_size
    if start_line is None and size > max_bytes:
        return (
            f"## File: {rel_display} [SKIPPED: {format_size(size)} > {format_size(max_bytes)} limit; request with `{rel_display}:1-200`]\n\n",
            f"Skipped ({format_size(size)} > {format_size(max_bytes)}): {rel_display}",
        )

    text = full_path.read_text(encoding="utf-8", errors="replace")
    if start_line is not None and end_line is not None:
        all_lines = text.splitlines()
        total = len(all_lines)
        s = max(1, start_line)
        e = min(total, end_line)
        sliced = all_lines[s - 1 : e]
        body = "\n".join(sliced)
        if body and not body.endswith("\n"):
            body += "\n"
        header = f"## File: {rel_display} (lines {s}-{e} of {total})"
    else:
        total = len(text.splitlines())
        body = text if (not text or text.endswith("\n")) else text + "\n"
        header = f"## File: {rel_display} ({total} lines)"

    fence = choose_fence(body)
    return f"{header}\n{fence}\n{body}{fence}\n\n", None


def run_safe_grep(root: Path, pattern: str, path_scope: str | None = None, max_matches: int = 60) -> str:
    if not pattern:
        return "## Grep: [EMPTY PATTERN]\n\n"

    # Prefer ripgrep if available, otherwise git grep
    rg_cmd = ["rg", "-n", "--no-heading", "--color=never", "-m", str(max_matches), "--", pattern]
    if path_scope:
        rg_cmd.append(path_scope)

    res = None
    try:
        res = subprocess.run(
            rg_cmd,
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        res = None

    if res is None:
        git_args = ["grep", "-n", "-I", "--", pattern]
        if path_scope:
            git_args.append(path_scope)
        res = run_git(git_args, root)

    if res is None:
        return f"## Grep: `{pattern}` [ERROR: neither rg nor git available]\n\n"

    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    if not lines:
        return f"## Grep: `{pattern}`\nNo matches found.\n\n"

    truncated_note = ""
    if len(lines) > max_matches:
        lines = lines[:max_matches]
        truncated_note = f"\n... (truncated to {max_matches} matches)"

    body = "\n".join(lines) + truncated_note + "\n"
    fence = choose_fence(body)
    return f"## Grep: `{pattern}` ({len(lines)} matches)\n{fence}\n{body}{fence}\n\n"


def run_git_diff_section(root: Path, target_arg: str = "", content_ignores: tuple[str, ...] = ()) -> str:
    target = target_arg.strip()
    if target.lower() in {"staged", "cached"}:
        diff_args = ["diff", "--cached"]
        label = "staged"
    elif target:
        diff_args = ["diff", target]
        label = target
    else:
        head_check = run_git(["rev-parse", "--verify", "--quiet", "HEAD"], root)
        if head_check is not None and head_check.returncode == 0:
            diff_args = ["diff", "HEAD"]
            label = "uncommitted"
        else:
            diff_args = ["diff", "--cached"]
            label = "staged"

    excludes = git_exclude_pathspecs(DEFAULT_ADDITIONAL_IGNORES + load_llmignore(root) + content_ignores)
    res = run_git([*diff_args, "--", ".", *excludes], root)
    if res is None or res.returncode != 0:
        err = res.stderr.strip() if res else "git not available"
        return f"## Git Diff ({label}) [ERROR: {err}]\n\n"

    diff_text = res.stdout
    if not diff_text.strip():
        return f"## Git Diff ({label})\nNo changes.\n\n"

    fence = choose_fence(diff_text)
    body = diff_text if diff_text.endswith("\n") else diff_text + "\n"
    return f"## Git Diff ({label})\n{fence}diff\n{body}{fence}\n\n"


def run_git_log_section(root: Path, count_arg: str = "") -> str:
    try:
        n = max(1, min(50, int(count_arg.strip()))) if count_arg.strip() else 10
    except ValueError:
        n = 10
    res = run_git(["log", f"-n{n}", "--oneline", "--decorate"], root)
    if res is None or res.returncode != 0:
        return "## Git Log [ERROR]\n\n"
    body = res.stdout if res.stdout.endswith("\n") else res.stdout + "\n"
    fence = choose_fence(body)
    return f"## Git Log (last {n})\n{fence}\n{body}{fence}\n\n"


def run_git_status_section(root: Path) -> str:
    res = run_git(["status", "--short"], root)
    if res is None or res.returncode != 0:
        return "## Git Status [ERROR]\n\n"
    body = res.stdout.strip() or "(clean working tree)"
    return f"## Git Status\n```\n{body}\n```\n\n"


def build_tree_section(
        root: Path,
        subdir: str | None = None,
        max_depth: int | None = None,
        content_ignores: tuple[str, ...] = DEFAULT_CONTENT_ONLY_IGNORES,
        max_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
) -> tuple[str, int]:
    target = (root / subdir).resolve() if subdir else root
    if not target.is_dir():
        return f"## File & Directory Structure ({subdir}) [MISSING DIRECTORY]\n\n", 0

    rel_files = list_repo_files(target)
    entries = inspect_tree_entries(target, rel_files, content_ignores=content_ignores, max_content_bytes=max_bytes)
    tree_lines = format_file_tree(entries, max_depth=max_depth)
    heading = f"## File & Directory Structure ({subdir})" if subdir else "## File & Directory Structure"
    header_root = subdir.rstrip("/") if subdir else "."
    body = "\n".join([header_root, *tree_lines]) + "\n"
    fence = choose_fence(body)
    return f"{heading}\n{fence}\n{body}{fence}\n\n", len(entries)


def resolve_requests_to_markdown(
        requests: list[ContextRequest],
        root: Path,
        max_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
) -> tuple[str, int, list[str]]:
    content_ignores = DEFAULT_ADDITIONAL_IGNORES + load_llmignore(root) + DEFAULT_CONTENT_ONLY_IGNORES
    chunks: list[str] = []
    warnings: list[str] = []
    seen_files: set[tuple[Path, int | None, int | None]] = set()
    file_count = 0

    all_repo_files: list[str] | None = None

    def get_repo_files() -> list[str]:
        nonlocal all_repo_files
        if all_repo_files is None:
            all_repo_files = list_repo_files(root)
        return all_repo_files

    def add_file(full_path: Path, start_ln: int | None = None, end_ln: int | None = None) -> None:
        nonlocal file_count
        resolved = full_path.resolve()
        key = (resolved, start_ln, end_ln)
        if key in seen_files:
            return
        seen_files.add(key)

        try:
            rel_display = resolved.relative_to(root).as_posix()
        except ValueError:
            rel_display = str(resolved)

        section, warn = format_file_section(
            rel_display,
            resolved,
            max_bytes=max_bytes,
            content_ignores=content_ignores,
            start_line=start_ln,
            end_line=end_ln,
        )
        if section:
            chunks.append(section)
            if warn:
                warnings.append(warn)
            else:
                file_count += 1

    for req in requests:
        if req.kind == "grep":
            chunks.append(run_safe_grep(root, req.arg))
        elif req.kind == "diff":
            chunks.append(run_git_diff_section(root, req.arg, DEFAULT_CONTENT_ONLY_IGNORES))
        elif req.kind == "log":
            chunks.append(run_git_log_section(root, req.arg))
        elif req.kind == "status":
            chunks.append(run_git_status_section(root))
        elif req.kind == "tree":
            sec, _ = build_tree_section(root, subdir=req.arg or None, max_bytes=max_bytes)
            chunks.append(sec)
        elif req.kind == "glob":
            pat = req.arg.lstrip("./")
            matched = [f for f in get_repo_files() if fnmatch.fnmatch(f, pat)]
            if not matched:
                warnings.append(f"Glob matched 0 files: {req.raw}")
                chunks.append(f"## Glob: `{req.raw}` [0 MATCHES]\n\n")
            for rel in matched:
                add_file(root / rel)
        elif req.kind == "line_range":
            p = Path(req.arg)
            full = p if p.is_absolute() else (root / p)
            add_file(full, req.start_line, req.end_line)
        elif req.kind == "path":
            p = Path(req.arg)
            full = p if p.is_absolute() else (root / p)
            if not full.exists():
                warnings.append(f"Missing: {req.raw}")
                chunks.append(f"## File: {req.raw} [MISSING]\n\n")
            elif full.is_dir():
                dir_files = list_repo_files(full)
                if not dir_files:
                    warnings.append(f"Empty directory: {req.raw}")
                for rel in dir_files:
                    add_file(full / rel)
            else:
                add_file(full)

    return "".join(chunks), file_count, warnings


def finish_copy(text: str, label: str, warnings: list[str]) -> int:
    write_text(text)
    approx_tokens = max(1, (len(text) + 3) // 4)
    for w in warnings:
        console.print(f"[yellow]  ! {w}[/]")
    console.print(
        f"[bold cyan]Copied {label}[/] [dim](~{approx_tokens / 1000:.1f}k tokens, {len(text):,} chars)[/]"
    )
    return 0


def cmd_init(
        root: Path,
        seed_paths: list[str],
        include_diff: bool,
        include_agents: bool,
        no_protocol: bool,
        max_depth: int | None,
        max_bytes: int,
) -> int:
    parts: list[str] = []
    warnings: list[str] = []

    if not no_protocol:
        parts.append(PROTOCOL_PROMPT.rstrip() + "\n\n")

    agents_path = root / "AGENTS.md"
    if include_agents and agents_path.is_file():
        sec, warn = format_file_section(
            "AGENTS.md",
            agents_path,
            max_bytes=max_bytes,
            content_ignores=DEFAULT_CONTENT_ONLY_IGNORES,
        )
        if sec:
            parts.append(sec)
        if warn:
            warnings.append(warn)
        console.print("[green]+ Auto-included AGENTS.md[/]")

    tree_sec, tree_count = build_tree_section(root, max_depth=max_depth, max_bytes=max_bytes)
    parts.append(tree_sec)
    console.print(f"[green]+ Added file tree ({tree_count} files)[/]")

    # Initial seed files from CLI args and/or Explorer FileDropList
    requests: list[ContextRequest] = []
    drop_paths = read_file_drop_list()
    if drop_paths:
        console.print(f"[green]+ Found {len(drop_paths)} clipboard FileDrop item(s)[/]")
        for p in drop_paths:
            requests.append(ContextRequest(kind="path", raw=str(p), arg=str(p)))
    if seed_paths:
        requests.extend(parse_request_lines(seed_paths, root))

    seed_count = 0
    if requests:
        seed_md, seed_count, seed_warnings = resolve_requests_to_markdown(requests, root, max_bytes=max_bytes)
        parts.append(seed_md)
        warnings.extend(seed_warnings)
        console.print(f"[green]+ Added {seed_count} seed file(s)[/]")

    if include_diff:
        parts.append(run_git_diff_section(root, "", DEFAULT_CONTENT_ONLY_IGNORES))
        console.print("[green]+ Added git diff[/]")

    label = f"init context ({tree_count} tree files" + (f", {seed_count} seed files)" if seed_count else ")")
    return finish_copy("".join(parts), label, warnings)


def cmd_context(root: Path, raw_items: list[str], max_bytes: int) -> int:
    requests: list[ContextRequest] = []

    if raw_items:
        requests = parse_request_lines(raw_items, root)
    else:
        drop_paths = read_file_drop_list()
        if drop_paths:
            console.print(f"[dim]Reading {len(drop_paths)} item(s) from clipboard FileDropList...[/]")
            requests = [ContextRequest(kind="path", raw=str(p), arg=str(p)) for p in drop_paths]
        else:
            clip = read_text()
            if not clip.strip():
                console.print("[yellow]Clipboard is empty and no paths were passed.[/]")
                return 1
            requests = parse_request_lines(clip.splitlines(), root)

    if not requests:
        console.print("[yellow]No valid file paths or directives found.[/]")
        return 1

    output, file_count, warnings = resolve_requests_to_markdown(requests, root, max_bytes=max_bytes)
    if not output.strip():
        console.print("[yellow]Nothing produced.[/]")
        return 1

    return finish_copy(output, f"{file_count} file(s) / {len(requests)} request(s)", warnings)


def cmd_grep(root: Path, pattern: str, path_scope: str | None) -> int:
    out = run_safe_grep(root, pattern, path_scope=path_scope)
    return finish_copy(out, f"grep '{pattern}'", [])


def cmd_diff(root: Path, target: str) -> int:
    out = run_git_diff_section(root, target, DEFAULT_CONTENT_ONLY_IGNORES)
    return finish_copy(out, "git diff", [])


def cmd_log(root: Path, count: int) -> int:
    out = run_git_log_section(root, str(count))
    return finish_copy(out, f"git log ({count})", [])


def cmd_tree(root: Path, subdir: str | None, max_depth: int | None, max_bytes: int) -> int:
    out, count = build_tree_section(root, subdir=subdir, max_depth=max_depth, max_bytes=max_bytes)
    return finish_copy(out, f"tree ({count} files)", [])