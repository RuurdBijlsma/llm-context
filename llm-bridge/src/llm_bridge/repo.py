from __future__ import annotations

import fnmatch
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

DEFAULT_ADDITIONAL_IGNORES = (
    ".sqlx/",
    "*.log",
    "media_dir/",
    ".kotlin/",
    ".idea/",
)

DEFAULT_CONTENT_ONLY_IGNORES = (
    "package-lock.json",
    "Cargo.lock",
    "uv.lock",
    "*.jar",
    "*.png",
    "*.webp",
    "*.ico",
    "*.ttf",
    "*.bin",
    "*.avif",
    "*.jxl",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.pdf",
    "*.exe",
    "*.dll",
    "*.so",
    "*.dylib",
    "*.wasm",
    "*.3mf",
)

IGNORED_WALK_DIRS = {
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

DEFAULT_MAX_CONTENT_BYTES = 250 * 1024

type _TreeDict = dict[str, _TreeDict | str]


@dataclass(frozen=True)
class RepoFileEntry:
    rel_path: str
    full_path: Path
    size: int
    annotation: str  # e.g. "(142L)", "(340KB)", "(bin/asset)"


def run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-c", "core.quotePath=false", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError:
        return None


def load_llmignore(root: Path) -> tuple[str, ...]:
    ignore_file = root / ".llmignore"
    if not ignore_file.is_file():
        return ()
    patterns: list[str] = []
    for line in ignore_file.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            patterns.append(stripped)
    return tuple(patterns)


def matches_patterns(rel_path: str, patterns: tuple[str, ...]) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    parts = norm.split("/")

    for raw in patterns:
        pat = raw.strip()
        if not pat or pat.startswith("#"):
            continue
        rooted = pat.startswith("/")
        is_dir = pat.endswith("/")
        core = pat.strip("/")
        if not core:
            continue

        if "/" in core or rooted:
            if rooted:
                if fnmatch.fnmatch(norm, core) or fnmatch.fnmatch(norm, f"{core}/*"):
                    return True
            else:
                if (
                    fnmatch.fnmatch(norm, core)
                    or fnmatch.fnmatch(norm, f"*/{core}")
                    or fnmatch.fnmatch(norm, f"*/{core}/*")
                    or fnmatch.fnmatch(norm, f"{core}/*")
                ):
                    return True
        else:
            if is_dir:
                if any(fnmatch.fnmatch(p, core) for p in parts[:-1]):
                    return True
            else:
                if any(fnmatch.fnmatch(p, core) for p in parts):
                    return True
    return False


def is_binary_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            chunk = f.read(8192)
        return b"\x00" in chunk
    except OSError:
        return True


def count_lines_fast(path: Path) -> int:
    count = 0
    last_byte = b""
    with path.open("rb") as f:
        while chunk := f.read(65536):
            count += chunk.count(b"\n")
            last_byte = chunk[-1:]
    if last_byte and last_byte != b"\n":
        count += 1
    return count


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes}B"
    return f"{(num_bytes + 1023) // 1024}KB"


def _ignore_match_path(rel: str, root: Path, ignore_root: Path | None) -> str:
    if ignore_root is None:
        return rel
    try:
        sub = root.resolve().relative_to(ignore_root.resolve()).as_posix()
    except ValueError:
        return rel
    if not sub or sub == ".":
        return rel
    return f"{sub.rstrip('/')}/{rel}"


def list_repo_files(
    root: Path,
    extra_ignores: tuple[str, ...] = (),
    ignore_root: Path | None = None,
) -> list[str]:
    """Return sorted relative POSIX paths under `root`, respecting .gitignore and extra ignores."""
    all_ignores = DEFAULT_ADDITIONAL_IGNORES + load_llmignore(ignore_root or root) + extra_ignores
    git_res = run_git(["ls-files", "--cached", "--others", "--exclude-standard"], root)

    candidates: list[str] = []
    if git_res is not None and git_res.returncode == 0:
        for line in git_res.stdout.splitlines():
            rel = line.strip().replace("\\", "/")
            if not rel:
                continue
            full = root / rel
            if not full.is_file():
                continue
            if matches_patterns(_ignore_match_path(rel, root, ignore_root), all_ignores):
                continue
            candidates.append(rel)
        return sorted(set(candidates))

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_WALK_DIRS)
        base = Path(dirpath).relative_to(root)
        for name in sorted(filenames):
            rel = (base / name).as_posix()
            if matches_patterns(_ignore_match_path(rel, root, ignore_root), all_ignores):
                continue
            candidates.append(rel)
    return sorted(set(candidates))


def inspect_tree_entries(
    root: Path,
    rel_paths: list[str],
    content_ignores: tuple[str, ...] = DEFAULT_CONTENT_ONLY_IGNORES,
    max_content_bytes: int = DEFAULT_MAX_CONTENT_BYTES,
) -> list[RepoFileEntry]:
    entries: list[RepoFileEntry] = []
    for rel in rel_paths:
        full = root / rel
        try:
            size = full.stat().st_size
        except OSError:
            continue

        if matches_patterns(rel, content_ignores) or is_binary_file(full):
            ann = f"({format_size(size)}, bin/asset)" if size > 0 else "(bin/asset)"
        elif size > max_content_bytes:
            ann = f"({format_size(size)})"
        else:
            try:
                lines = count_lines_fast(full)
                ann = f"({lines}L)"
            except OSError:
                ann = f"({format_size(size)})"

        entries.append(RepoFileEntry(rel_path=rel, full_path=full, size=size, annotation=ann))
    return entries


def format_file_tree(
    entries: list[RepoFileEntry],
    max_depth: int | None = None,
) -> list[str]:
    if max_depth is not None and max_depth < 1:
        max_depth = 1
    tree: _TreeDict = {}

    for entry in entries:
        parts = entry.rel_path.split("/")
        if max_depth is not None and len(parts) > max_depth:
            curr = tree
            for part in parts[: max_depth - 1]:
                node = curr.setdefault(part, {})
                if isinstance(node, str):
                    break
                curr = node
            else:
                collapsed_dir = parts[max_depth - 1]
                if collapsed_dir not in curr:
                    curr[collapsed_dir] = "(...)"
            continue

        curr = tree
        for part in parts[:-1]:
            node = curr.setdefault(part, {})
            if isinstance(node, str):
                node = {}
                curr[part] = node
            curr = node
        curr[parts[-1]] = entry.annotation

    lines: list[str] = []

    def walk(node: _TreeDict, indent: str) -> None:
        keys = sorted(node.keys(), key=lambda k: (not isinstance(node[k], dict), k.lower()))
        for idx, name in enumerate(keys):
            is_last = idx == len(keys) - 1
            marker = "\\-- " if is_last else "+-- "
            val = node[name]
            if isinstance(val, dict):
                lines.append(f"{indent}{marker}{name}/")
                next_indent = indent + ("    " if is_last else "|   ")
                walk(val, next_indent)
            elif val == "(...)":
                lines.append(f"{indent}{marker}{name}/ (...)")
            else:
                lines.append(f"{indent}{marker}{name} {val}")

    walk(tree, "")
    return lines


def build_repo_name_index(root: Path) -> dict[str, list[Path]]:
    by_name: dict[str, list[Path]] = {}
    for rel in list_repo_files(root):
        p = Path(rel)
        by_name.setdefault(p.name, []).append(p)
    return by_name


def git_exclude_pathspecs(patterns: tuple[str, ...]) -> list[str]:
    specs: list[str] = []
    for raw in patterns:
        pat = raw.strip()
        if not pat or pat.startswith("#"):
            continue
        rooted = pat.startswith("/")
        is_dir = pat.endswith("/")
        core = pat.strip("/")
        if not core:
            continue
        prefix = "" if rooted else "**/"
        if is_dir:
            specs.append(f":(exclude,glob){prefix}{core}/**")
        else:
            specs.append(f":(exclude,glob){prefix}{core}")
            specs.append(f":(exclude,glob){prefix}{core}/**")
    return specs


def rg_exclude_globs(patterns: tuple[str, ...]) -> list[str]:
    args: list[str] = []
    for raw in patterns:
        pat = raw.strip()
        if not pat or pat.startswith("#"):
            continue
        rooted = pat.startswith("/")
        is_dir = pat.endswith("/")
        core = pat.strip("/")
        if not core:
            continue
        prefix = "/" if rooted else ""
        if is_dir:
            args.extend(["--glob", f"!{prefix}{core}/**"])
        else:
            args.extend(["--glob", f"!{prefix}{core}"])
            args.extend(["--glob", f"!{prefix}{core}/**"])
    return args
