from pathlib import Path

from llm_bridge.repo import (
    RepoFileEntry,
    count_lines_fast,
    format_file_tree,
    git_exclude_pathspecs,
    is_binary_file,
    list_repo_files,
    matches_patterns,
    rg_exclude_globs,
)


def test_matches_patterns_rooted_and_wildcards():
    patterns = ("/dist-*", "/docs/", "*.log", "cache/")
    assert matches_patterns("dist-v1/app.js", patterns)
    assert matches_patterns("docs/guide.md", patterns)
    assert not matches_patterns("src/docs/guide.md", patterns)
    assert matches_patterns("a/b/debug.log", patterns)
    assert matches_patterns("src/cache/item.json", patterns)
    assert not matches_patterns("src/main.py", patterns)


def test_list_repo_files_respects_rooted_llmignore_in_subdir(tmp_path: Path):
    (tmp_path / ".llmignore").write_text("/src/generated/\n*.tmp\n", encoding="utf-8")
    (tmp_path / "src" / "generated").mkdir(parents=True)
    (tmp_path / "src" / "generated" / "gen.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "src" / "scratch.tmp").write_text("tmp\n", encoding="utf-8")

    files = list_repo_files(tmp_path / "src", ignore_root=tmp_path)
    assert files == ["app.py"]


def test_format_file_tree_depth_clamps_non_positive():
    entries = [
        RepoFileEntry("a/b/c.py", Path("a/b/c.py"), 10, "(1L)"),
        RepoFileEntry("top.py", Path("top.py"), 5, "(1L)"),
    ]
    lines = format_file_tree(entries, max_depth=0)
    assert "+-- a/ (...)" in lines
    assert "\\-- top.py (1L)" in lines


def test_count_lines_fast_and_binary_detection(tmp_path: Path):
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    assert count_lines_fast(empty) == 0

    no_nl = tmp_path / "one.txt"
    no_nl.write_bytes(b"hello")
    assert count_lines_fast(no_nl) == 1
    assert not is_binary_file(no_nl)

    binary = tmp_path / "bin.dat"
    binary.write_bytes(b"\x00\x01\x02")
    assert is_binary_file(binary)


def test_rg_exclude_globs_and_git_pathspecs():
    patterns = (".sqlx/", "/docs/", "*.log", "/src/generated")
    assert rg_exclude_globs(patterns) == [
        "--glob",
        "!.sqlx/**",
        "--glob",
        "!/docs/**",
        "--glob",
        "!*.log",
        "--glob",
        "!*.log/**",
        "--glob",
        "!/src/generated",
        "--glob",
        "!/src/generated/**",
    ]
    assert git_exclude_pathspecs(patterns) == [
        ":(exclude,glob)**/.sqlx/**",
        ":(exclude,glob)docs/**",
        ":(exclude,glob)**/*.log",
        ":(exclude,glob)**/*.log/**",
        ":(exclude,glob)src/generated",
        ":(exclude,glob)src/generated/**",
    ]
