import subprocess
from pathlib import Path

from llm_bridge.context_cmd import (
    ContextRequest,
    extract_request_lines_from_text,
    parse_request_lines,
    resolve_requests_to_markdown,
    run_safe_grep,
)


def test_extract_request_lines_prefers_fenced_blocks():
    clip = (
        "Here are the files I need to inspect:\n\n"
        "```text\n"
        "src/app.py\n"
        "grep: MySymbol\n"
        "```\n\n"
        "Thanks!\n"
    )
    assert extract_request_lines_from_text(clip) == ["src/app.py", "grep: MySymbol"]


def test_extract_request_lines_falls_back_when_unfenced():
    clip = "src/app.py\nsrc/util.py:10-20\n"
    assert extract_request_lines_from_text(clip) == ["src/app.py", "src/util.py:10-20"]


def test_glob_supports_double_star_zero_dirs(tmp_path: Path):
    (tmp_path / "src" / "routes").mkdir(parents=True)
    (tmp_path / "src" / "v1" / "routes").mkdir(parents=True)
    (tmp_path / "src" / "routes" / "root.rs").write_text("// root\n", encoding="utf-8")
    (tmp_path / "src" / "v1" / "routes" / "user.rs").write_text("// user\n", encoding="utf-8")
    (tmp_path / "src" / "main.rs").write_text("// main\n", encoding="utf-8")

    reqs = parse_request_lines(["src/**/routes/*.rs"], tmp_path)
    md, count, warnings = resolve_requests_to_markdown(reqs, tmp_path)

    assert not warnings
    assert count == 2
    assert "src/routes/root.rs" in md
    assert "src/v1/routes/user.rs" in md
    assert "src/main.rs" not in md


def test_blocks_path_traversal_for_ai_requests(tmp_path: Path):
    outside = tmp_path.parent / "secret.txt"
    outside.write_text("topsecret", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()

    reqs = parse_request_lines(["../secret.txt"], repo, allow_outside_root=False)
    md, count, warnings = resolve_requests_to_markdown(reqs, repo)

    assert count == 0
    assert "topsecret" not in md
    assert "escapes repository root" in md
    assert warnings

    allowed_reqs = parse_request_lines([str(outside)], repo, allow_outside_root=True)
    md2, count2, warnings2 = resolve_requests_to_markdown(allowed_reqs, repo)
    assert count2 == 1
    assert "topsecret" in md2
    assert not warnings2


def test_out_of_range_line_slice(tmp_path: Path):
    f = tmp_path / "short.py"
    f.write_text("a\nb\n", encoding="utf-8")

    reqs = [ContextRequest(kind="line_range", raw="short.py:100-200", arg="short.py", start_line=100, end_line=200)]
    md, count, warnings = resolve_requests_to_markdown(reqs, tmp_path)

    assert count == 0
    assert "EMPTY RANGE" in md
    assert warnings


def test_run_safe_grep_truncation_and_llmignore(tmp_path: Path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / ".llmignore").write_text("ignored.txt\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("NEEDLE_TOKEN\n", encoding="utf-8")
    (tmp_path / "kept.py").write_text("NEEDLE_TOKEN\nNEEDLE_TOKEN\nNEEDLE_TOKEN\n", encoding="utf-8")
    subprocess.run(["git", "add", "kept.py", "ignored.txt"], cwd=tmp_path, check=True, capture_output=True)

    out = run_safe_grep(tmp_path, "NEEDLE_TOKEN", max_matches=2)
    assert "ignored.txt" not in out
    assert "kept.py" in out
    assert "2 shown, truncated" in out
