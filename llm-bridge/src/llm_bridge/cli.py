from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

from rich.console import Console

from llm_bridge.apply_cmd import cmd_apply
from llm_bridge.context_cmd import (
    cmd_context,
    cmd_diff,
    cmd_grep,
    cmd_init,
    cmd_log,
    cmd_tree,
)
from llm_bridge.repo import DEFAULT_MAX_CONTENT_BYTES

console = Console()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="llm",
        description="Human-as-MCP clipboard bridge for web AI coding sessions.",
    )
    parser.add_argument(
        "-C",
        "--dir",
        default=".",
        help="Target repository directory (default: current directory).",
    )
    parser.add_argument(
        "--max-kb",
        type=int,
        default=DEFAULT_MAX_CONTENT_BYTES // 1024,
        help="Max file size in KB for full-file inclusion (default: 250).",
    )

    sub = parser.add_subparsers(dest="command")

    # llm init
    p_init = sub.add_parser(
        "init",
        aliases=["i"],
        help="Build starter session context (protocol + AGENTS.md + tree + optional seed files).",
    )
    p_init.add_argument(
        "paths",
        nargs="*",
        help="Optional seed file/folder paths or globs (clipboard FileDropList is also included).",
    )
    p_init.add_argument("-d", "--diff", action="store_true", help="Include uncommitted git diff.")
    p_init.add_argument("--no-agents", action="store_true", help="Do not auto-include root AGENTS.md.")
    p_init.add_argument("--no-protocol", action="store_true", help="Do not prepend AI workspace protocol.")
    p_init.add_argument("--depth", type=int, default=None, help="Max directory depth for file tree.")

    # llm context
    p_ctx = sub.add_parser(
        "context",
        aliases=["c", "ctx"],
        help="Fulfill AI path/grep/diff/log requests from clipboard (or CLI args) back to clipboard.",
    )
    p_ctx.add_argument(
        "items",
        nargs="*",
        help="Optional paths/globs/directives. If omitted, reads clipboard FileDropList or text.",
    )

    # llm apply
    p_apply = sub.add_parser(
        "apply",
        aliases=["a"],
        help="Parse AI response (full files & SEARCH/REPLACE blocks) and write changes locally.",
    )
    p_apply.add_argument(
        "source",
        nargs="?",
        default=None,
        help="Optional markdown file path, or '-' for stdin. Defaults to clipboard.",
    )
    p_apply.add_argument("-n", "--dry-run", action="store_true", help="Parse and show summary without writing.")
    p_apply.add_argument("-y", "--yes", action="store_true", help="Apply selected changes without prompting.")
    p_apply.add_argument("--no-warnings", action="store_true", help="Deselect WARN_PARTIAL blocks.")
    p_apply.add_argument("-v", "--verbose", action="store_true", help="Show skipped non-file code blocks.")

    # llm grep
    p_grep = sub.add_parser("grep", aliases=["g"], help="Search repo and copy formatted results to clipboard.")
    p_grep.add_argument("pattern", help="Search pattern (rg / git grep).")
    p_grep.add_argument("path", nargs="?", default=None, help="Optional subdirectory/file scope.")

    # llm diff
    p_diff = sub.add_parser("diff", aliases=["d"], help="Copy git diff to clipboard.")
    p_diff.add_argument("target", nargs="?", default="", help="Optional ref or 'staged' (default: uncommitted).")

    # llm log
    p_log = sub.add_parser("log", help="Copy recent git log to clipboard.")
    p_log.add_argument("count", nargs="?", type=int, default=10, help="Number of commits (default: 10).")

    # llm tree
    p_tree = sub.add_parser("tree", aliases=["t"], help="Copy repo/subdir file tree with line counts to clipboard.")
    p_tree.add_argument("subdir", nargs="?", default=None, help="Optional subdirectory.")
    p_tree.add_argument("--depth", type=int, default=None, help="Max directory depth.")

    return parser


def main(argv: list[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.command:
        parser.print_help()
        return 0

    root = Path(args.dir).resolve()
    if not root.is_dir():
        console.print(f"[red]Target directory does not exist:[/] {root}")
        return 1

    max_bytes = max(1, args.max_kb) * 1024
    cmd = args.command

    try:
        if cmd in {"init", "i"}:
            return cmd_init(
                root=root,
                seed_paths=args.paths,
                include_diff=args.diff,
                include_agents=not args.no_agents,
                no_protocol=args.no_protocol,
                max_depth=args.depth,
                max_bytes=max_bytes,
            )
        if cmd in {"context", "c", "ctx"}:
            return cmd_context(root=root, raw_items=args.items, max_bytes=max_bytes)
        if cmd in {"apply", "a"}:
            return cmd_apply(
                root=root,
                source=args.source,
                dry_run=args.dry_run,
                yes=args.yes,
                no_warnings=args.no_warnings,
                verbose=args.verbose,
            )
        if cmd in {"grep", "g"}:
            return cmd_grep(root=root, pattern=args.pattern, path_scope=args.path)
        if cmd in {"diff", "d"}:
            return cmd_diff(root=root, target=args.target)
        if cmd == "log":
            return cmd_log(root=root, count=args.count)
        if cmd in {"tree", "t"}:
            return cmd_tree(root=root, subdir=args.subdir, max_depth=args.depth, max_bytes=max_bytes)
    except KeyboardInterrupt:
        console.print("\n[dim]Interrupted.[/]")
        return 130

    parser.print_help()
    return 1
