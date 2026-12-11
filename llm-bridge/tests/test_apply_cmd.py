from pathlib import Path

from llm_bridge.apply_cmd import (
    SearchReplaceHunk,
    apply_hunks_to_text,
    build_plan,
    clean_candidate,
    extract_path_for_block,
    html_to_markdown,
    parse_markdown_blocks,
    parse_search_replace_hunks,
    wrap_unfenced_search_replace,
    write_selected,
)


def test_clean_candidate_allows_long_dotfiles():
    assert clean_candidate("llm-bridge/.python-version") == "llm-bridge/.python-version"
    assert clean_candidate(".pre-commit-config.yaml") == ".pre-commit-config.yaml"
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
        '<p>### File: <code>src/run.sh</code></p>'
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
    assert err is not None and "0 times" in err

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
    assert updated2 == "a\nb_new\n\nc\n"

    # Empty REPLACE deletes matched lines cleanly
    del_hunks, parse_err = parse_search_replace_hunks([
        "<<<<<<< SEARCH",
        "b_new",
        "=======",
        ">>>>>>> REPLACE",
    ])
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
    text = (
        "### File: `src/app.py`\n"
        "<<<<<<< SEARCH\n"
        "old\n"
        "=======\n"
        "new\n"
        ">>>>>>> REPLACE\n\n"
        "---\n"
        "```bash\n"
        "pytest\n"
        "```\n"
    )
    wrapped = wrap_unfenced_search_replace(text)
    assert wrapped is not None
    blocks = parse_markdown_blocks(wrapped)
    assert len(blocks) == 2
    assert blocks[0][2][0] == "<<<<<<< SEARCH"
    assert blocks[1][0] == "bash"
