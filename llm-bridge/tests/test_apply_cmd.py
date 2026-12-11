from pathlib import Path

from llm_bridge.apply_cmd import (
    SearchReplaceHunk,
    apply_hunks_to_text,
    apply_selection_command,
    build_plan,
    clean_candidate,
    cmd_apply,
    extract_path_for_block,
    html_to_markdown,
    parse_markdown_blocks,
    parse_search_replace_hunks,
    wrap_unfenced_search_replace,
    write_selected,
)


def test_clean_candidate_allows_long_dotfiles_and_extensionless():
    assert clean_candidate("llm-bridge/.python-version") == "llm-bridge/.python-version"
    assert clean_candidate(".pre-commit-config.yaml") == ".pre-commit-config.yaml"
    assert clean_candidate("justfile") == "justfile"
    assert clean_candidate("https://example.com/a.py") is None


def test_diff_block_does_not_overwrite_source_file():
    path = extract_path_for_block(
        info_string="diff",
        language="diff",
        preceding_lines=["### File: `src/app.py`"],
        content_lines=["--- a/src/app.py", "+++ b/src/app.py"],
    )
    assert path is None

    patch_path = extract_path_for_block(
        info_string="diff",
        language="diff",
        preceding_lines=["### File: `patches/fix.patch`"],
        content_lines=["--- a/src/app.py", "+++ b/src/app.py"],
    )
    assert patch_path == "patches/fix.patch"


def test_html_to_markdown_preserves_code_language():
    html = (
        "<p>### File: <code>src/run.sh</code></p>"
        '<div class="hdr"><button>Copy</button></div>'
        '<pre><code class="language-bash">echo hi\n</code></pre>'
    )
    md = html_to_markdown(html)
    blocks = parse_markdown_blocks(md)
    assert len(blocks) == 1
    info, _, content, truncated = blocks[0]
    assert info == "bash"
    assert content == ["echo hi"]
    assert not truncated


def test_apply_hunks_line_boundary_and_trailing_blank_lines():
    original = "def fn():\n    return result_map\n"
    hunks = [SearchReplaceHunk(search="return result", replace="return other")]
    updated, err = apply_hunks_to_text(original, hunks)
    assert updated is None
    assert err is not None
    assert "0 times" in err

    # Preserve trailing blank line in SEARCH and REPLACE
    original2 = "a\nb\n\nc\n"
    hunk_lines = [
        "<<<<<<< SEARCH",
        "b",
        "",
        "=======",
        "b_new",
        "",
        ">>>>>>> REPLACE",
    ]
    parsed, parse_err = parse_search_replace_hunks(hunk_lines)
    assert parse_err is None
    updated2, apply_err = apply_hunks_to_text(original2, parsed)
    assert apply_err is None
    assert updated2 is not None
    assert updated2 == "a\nb_new\n\nc\n"

    # Empty REPLACE deletes matched lines cleanly
    del_hunks, parse_err = parse_search_replace_hunks(
        [
            "<<<<<<< SEARCH",
            "b_new",
            "=======",
            ">>>>>>> REPLACE",
        ]
    )
    assert parse_err is None
    updated3, apply_err = apply_hunks_to_text(updated2, del_hunks)
    assert apply_err is None
    assert updated3 == "a\n\nc\n"


def test_build_plan_same_does_not_deselect_patch_and_merges_delta(tmp_path: Path):
    target = tmp_path / "src" / "app.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"line1\r\nline2\r\nline3\r\n")

    md = (
        "### File: `src/app.py`\n"
        "```python\n"
        "<<<<<<< SEARCH\n"
        "line1\n"
        "=======\n"
        "line1_a\n"
        ">>>>>>> REPLACE\n"
        "```\n\n"
        "### File: `src/app.py`\n"
        "```python\n"
        "<<<<<<< SEARCH\n"
        "line3\n"
        "=======\n"
        "line3_b\n"
        ">>>>>>> REPLACE\n"
        "```\n\n"
        "### File: `src/app.py`\n"
        "```python\n"
        "line1\n"
        "line2\n"
        "line3\n"
        "```\n"
    )
    plan = build_plan(md, tmp_path)
    assert [b.status for b in plan] == ["PATCH", "PATCH", "SAME"]
    assert not plan[0].selected
    assert plan[1].selected
    assert not plan[2].selected
    # Cumulative delta vs disk: 2 lines changed
    assert plan[1].added_lines == 2
    assert plan[1].removed_lines == 2

    created, updated, _ = write_selected(plan)
    assert (created, updated) == (0, 1)
    assert target.read_bytes() == b"line1_a\r\nline2\r\nline3_b\r\n"


def test_wrap_unfenced_search_replace_respects_existing_fences():
    text = "### File: `src/app.py`\n<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE\n\n---\n```bash\npytest\n```\n"
    wrapped = wrap_unfenced_search_replace(text)
    assert wrapped is not None
    blocks = parse_markdown_blocks(wrapped)
    assert len(blocks) == 2
    assert blocks[0][2][0] == "<<<<<<< SEARCH"
    assert blocks[1][0] == "bash"


def test_extract_path_variants_and_prose_guard():
    assert extract_path_for_block("python:src/app.py", "python", [], []) == "src/app.py"
    assert extract_path_for_block("toml:pyproject.toml", "toml", [], []) == "pyproject.toml"
    assert extract_path_for_block("src/app.py", "src/app.py", [], []) == "src/app.py"
    assert extract_path_for_block('ts title="src/web/app.ts"', "ts", [], []) == "src/web/app.ts"
    assert extract_path_for_block("python", "python", ["Rename `old/a.py` -> `new/b.py`"], []) == "new/b.py"
    assert extract_path_for_block("python", "python", ["**File**: `src/bold.py`"], []) == "src/bold.py"
    assert extract_path_for_block("python", "python", ["- File: `src/bullet.py`"], []) == "src/bullet.py"
    assert extract_path_for_block("python", "python", [], ["# File: src/from_comment.py"]) == "src/from_comment.py"
    assert extract_path_for_block("just", "just", [], ["# File: justfile"]) == "justfile"
    assert extract_path_for_block("python", "python", [], ["// src/from_cpp_comment.cpp"]) == "src/from_cpp_comment.cpp"

    # Explicit file header supports extensionless names and overrides incidental prose filenames
    assert (
        extract_path_for_block(
            "just",
            "just",
            ["If sh.exe is missing, it fails.", "### File: `justfile`"],
            ["default:"],
        )
        == "justfile"
    )
    assert extract_path_for_block("bash", "bash", ["### File: `scripts/deploy`"], ["echo hi"]) == "scripts/deploy"

    # Shell block should ignore incidental prose filenames unless explicitly labeled
    assert extract_path_for_block("bash", "bash", ["Run tests for src/app.py:"], ["pytest"]) is None
    assert extract_path_for_block("bash", "bash", ["### File: `scripts/run.sh`"], ["pytest"]) == "scripts/run.sh"


def test_markdown_full_file_with_nested_search_replace_example(tmp_path: Path):
    target = tmp_path / "docs" / "protocol.md"
    target.parent.mkdir(parents=True)
    target.write_text("# Old\n", encoding="utf-8")

    md = (
        "### File: `docs/protocol.md`\n"
        "````markdown\n"
        "# Protocol\n\n"
        "Example:\n"
        "```\n"
        "<<<<<<< SEARCH\n"
        "old\n"
        "=======\n"
        "new\n"
        ">>>>>>> REPLACE\n"
        "```\n"
        "````\n"
    )
    plan = build_plan(md, tmp_path)
    assert len(plan) == 1
    assert plan[0].mode == "FULL"
    assert plan[0].status == "UPDATE"
    assert plan[0].selected


def test_sep_marker_allows_short_rst_underline_inside_search(tmp_path: Path):
    target = tmp_path / "README.rst"
    target.write_text("Title\n=====\nold body\n", encoding="utf-8")

    md = (
        "### File: `README.rst`\n"
        "```rst\n"
        "<<<<<<< SEARCH\n"
        "Title\n"
        "=====\n"
        "old body\n"
        "=======\n"
        "Title\n"
        "=====\n"
        "new body\n"
        ">>>>>>> REPLACE\n"
        "```\n"
    )
    plan = build_plan(md, tmp_path)
    assert len(plan) == 1
    assert plan[0].status == "PATCH"
    write_selected(plan)
    assert target.read_text(encoding="utf-8") == "Title\n=====\nnew body\n"


def test_build_plan_guards_warnings_truncation_and_new_plus_patch(tmp_path: Path):
    (tmp_path / "src" / "v1.0").mkdir(parents=True)
    (tmp_path / "src" / "unique.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "a").mkdir(parents=True)
    (tmp_path / "b").mkdir(parents=True)
    (tmp_path / "a" / "dup.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b" / "dup.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "src" / "latin1.txt").write_bytes(b"caf\xe9\n")
    (tmp_path / "src" / "big.py").write_text("".join(f"line_{i} = {i}\n" for i in range(40)), encoding="utf-8")

    md = (
        "### File: `../outside.py`\n```python\nx = 1\n```\n\n"
        "### File: `.git/config`\n```ini\n[core]\n```\n\n"
        "### File: `src/v1.0`\n```text\nhi\n```\n\n"
        "### File: `unique.py`\n```python\na = 2\n```\n\n"
        "### File: `dup.py`\n```python\nx = 3\n```\n\n"
        "### File: `src/latin1.txt`\n```text\n<<<<<<< SEARCH\ncaf\n=======\ntea\n>>>>>>> REPLACE\n```\n\n"
        "### File: `src/big.py`\n```python\n# ... existing code ...\npass\n```\n\n"
        "### File: `src/brand_new.py`\n```python\nx = 1\ny = 2\n```\n\n"
        "### File: `src/brand_new.py`\n```python\n<<<<<<< SEARCH\ny = 2\n=======\ny = 3\n>>>>>>> REPLACE\n```\n\n"
        "### File: `src/cut.py`\n```python\ndef f():\n"
    )
    plan = build_plan(md, tmp_path)
    statuses = [b.status for b in plan]
    assert statuses == [
        "UNSAFE",  # ../outside.py
        "UNSAFE",  # .git/config
        "UNSAFE",  # existing directory src/v1.0
        "UPDATE",  # unique.py resolved from repo
        "AMBIGUOUS",  # dup.py
        "PATCH_FAIL",  # latin1.txt non-UTF-8
        "WARN_PARTIAL",  # big.py placeholder + shrinkage
        "NEW",  # brand_new.py (merged into next block)
        "PATCH",  # brand_new.py cumulative patch
        "TRUNCATED",  # cut.py unclosed fence
    ]
    assert not plan[7].selected
    assert plan[8].selected

    apply_selection_command(plan, "!7")
    assert not plan[6].selected
    assert plan[3].selected
    assert plan[8].selected

    created, updated, _ = write_selected(plan)
    assert (created, updated) == (1, 1)
    assert (tmp_path / "src" / "brand_new.py").read_text(encoding="utf-8") == "x = 1\ny = 3\n"


def test_cmd_apply_returns_nonzero_on_errors_with_dry_run_or_yes(tmp_path: Path):
    target = tmp_path / "src" / "ok.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")

    response = tmp_path / "response.md"
    response.write_text(
        "### File: `src/ok.py`\n```python\nx = 2\n```\n\n"
        "### File: `src/missing.py`\n```python\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n```\n",
        encoding="utf-8",
    )

    assert cmd_apply(tmp_path, str(response), dry_run=True, yes=False, no_warnings=False, verbose=False) == 1
    assert target.read_text(encoding="utf-8") == "x = 1\n"

    assert cmd_apply(tmp_path, str(response), dry_run=False, yes=True, no_warnings=False, verbose=False) == 1
    assert target.read_text(encoding="utf-8") == "x = 2\n"
