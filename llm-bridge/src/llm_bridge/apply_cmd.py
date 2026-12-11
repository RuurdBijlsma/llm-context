from __future__ import annotations

import difflib
import re
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from rich.console import Console
from rich.table import Table

from llm_bridge.clipboard import read_html_clipboard, read_text, write_text
from llm_bridge.repo import build_repo_name_index, is_binary_file, run_git

console = Console()

FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
QUOTED_ATTR_RE = re.compile(r"""(?:file|path|title)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
UNQUOTED_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/\\.-])"
    r"((?:\.{0,2}[/\\])?(?:[A-Za-z0-9_.\-]+[/\\])+[A-Za-z0-9_.\-]+)"
    r"(?![A-Za-z0-9_:/\\.-])"
)
COMMENT_PREFIX_RE = re.compile(r"^\s*(?://+|#+|--+|/\*+|\*|<!--)\s*(.+?)(?:\s*\*/|\s*-->)?\s*$")
ARROW_SPLIT_RE = re.compile(r"(?:->|→)")
EXPLICIT_FILE_HEADER_RE = re.compile(
    r"^\s*(?:(?:#{1,6}|[-*]|\d+[.)])\s+)?(?:\*\*|__)?(?:new\s+file|update\s+file|file|path)(?:\*\*|__)?\s*:",
    re.IGNORECASE,
)

SEARCH_MARKER_RE = re.compile(r"^<{5,}\s*SEARCH\s*$")
SEP_MARKER_RE = re.compile(r"^={7,}\s*$")
REPLACE_MARKER_RE = re.compile(r"^>{5,}\s*REPLACE\s*$")

NON_FILE_PROSE_LANGS = {
    "bash",
    "sh",
    "zsh",
    "shell",
    "powershell",
    "pwsh",
    "ps1",
    "cmd",
    "bat",
    "console",
    "diff",
    "patch",
    "text",
    "txt",
}

EXTENSIONLESS_NAMES = {
    "Dockerfile",
    "Makefile",
    "justfile",
    "Justfile",
    "Jenkinsfile",
    "Procfile",
    "Rakefile",
    "Gemfile",
    "Vagrantfile",
    "Brewfile",
    "CODEOWNERS",
    "LICENSE",
    "CMakeLists.txt",
    ".gitignore",
    ".gitattributes",
    ".editorconfig",
    ".env.example",
    ".llmignore",
}

PARTIAL_MARKERS = (
    re.compile(r"^\s*(?://|#|/\*|\*|<!--)\s*\.{3}\s*(?:existing|unchanged|rest|more|omitted|snip)", re.I),
    re.compile(r"^\s*(?://|#)\s*(?:existing code|rest of (?:the )?file|unchanged)", re.I),
    re.compile(r"^\s*(?://|#)\s*\.{3}\s*$"),
    re.compile(r"^\s*/\*\s*\.{3}\s*\*/\s*$"),
)


@dataclass
class SearchReplaceHunk:
    search: str
    replace: str
    search_lines: tuple[str, ...] | None = None
    replace_lines: tuple[str, ...] | None = None


@dataclass
class ParsedBlock:
    index: int
    raw_path: str | None
    resolved_path: Path | None
    rel_display: str
    language: str
    mode: str  # FULL, PATCH
    content: str
    truncated: bool
    status: str  # NEW, PATCH, UPDATE, SAME, WARN_PARTIAL, PATCH_FAIL, TRUNCATED, NO_PATH, AMBIGUOUS, UNSAFE
    note: str = ""
    error_detail: str = ""
    hunk_count: int = 0
    line_ending: str = "\n"
    added_lines: int = 0
    removed_lines: int = 0
    selected: bool = False


def clean_candidate(raw: str, allow_extensionless: bool = False) -> str | None:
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

    if allow_extensionless:
        return s

    is_dotfile = name.startswith(".") and len(name) > 1
    is_git_internal = ".git" in s.split("/")
    has_ext = "." in name and not name.endswith(".") and (len(name.rsplit(".", 1)[-1]) <= 12 or is_dotfile)
    if has_ext or name in EXTENSIONLESS_NAMES or is_git_internal:
        return s
    return None


def is_solely_backtick_path(line: str) -> bool:
    s = line.strip().lstrip("#").strip()
    if s.startswith("**") and s.endswith("**"):
        s = s[2:-2].strip()
    return bool(re.fullmatch(r"`[^`\n]+`", s))


def extract_path_from_line(line: str, allow_extensionless: bool = False) -> str | None:
    if ARROW_SPLIT_RE.search(line):
        right = ARROW_SPLIT_RE.split(line)[-1]
        found = extract_path_from_line(right, allow_extensionless=allow_extensionless)
        if found:
            return found

    backtick_candidates = [
        c
        for span in BACKTICK_SPAN_RE.findall(line)
        if (c := clean_candidate(span, allow_extensionless=allow_extensionless)) is not None
    ]
    for c in backtick_candidates:
        if "/" in c:
            return c
    if backtick_candidates:
        return backtick_candidates[0]

    for m in UNQUOTED_PATH_RE.findall(line):
        c = clean_candidate(m, allow_extensionless=allow_extensionless)
        if c:
            return c

    if ":" in line:
        after_colon = line.split(":", 1)[1].strip().split()
        if len(after_colon) == 1:
            c = clean_candidate(after_colon[0], allow_extensionless=allow_extensionless)
            if c:
                return c

    return None


def _accept_path_for_language(candidate: str, language: str) -> str | None:
    if language.lower() in {"diff", "patch"} and not candidate.lower().endswith((".diff", ".patch")):
        return None
    return candidate


def extract_path_for_block(
    info_string: str,
    language: str,
    preceding_lines: list[str],
    content_lines: list[str],
) -> str | None:
    # 1. Fence info string: ```kotlin:app/src/Foo.kt or ```ts title="src/app.ts"
    attr_match = QUOTED_ATTR_RE.search(info_string)
    if attr_match:
        c = clean_candidate(attr_match.group(1), allow_extensionless=True)
        if c:
            return _accept_path_for_language(c, language)

    if ":" in info_string:
        _, maybe_path = info_string.split(":", 1)
        c = clean_candidate(maybe_path.strip().split()[0] if maybe_path.strip() else "")
        if c:
            return _accept_path_for_language(c, language)

    for token in info_string.strip().split():
        c = clean_candidate(token)
        if c and "/" in c:
            return _accept_path_for_language(c, language)

    # 2. Preceding prose lines (up to 3 non-empty lines, stopping at horizontal rules)
    is_non_file_lang = language.lower() in NON_FILE_PROSE_LANGS
    recent_non_empty: list[str] = []
    for line in reversed(preceding_lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped in {"---", "***", "___"}:
            break
        recent_non_empty.append(stripped)
        if len(recent_non_empty) >= 3:
            break

    # Prefer explicit file headers over incidental prose filenames
    for stripped in recent_non_empty:
        is_explicit = bool(EXPLICIT_FILE_HEADER_RE.match(stripped))
        if is_explicit or is_solely_backtick_path(stripped):
            found = extract_path_from_line(stripped, allow_extensionless=is_explicit)
            if found:
                return _accept_path_for_language(found, language)

    if not is_non_file_lang:
        for stripped in recent_non_empty:
            found = extract_path_from_line(stripped)
            if found:
                return _accept_path_for_language(found, language)

    # 3. First non-empty comment line inside code block
    if not is_non_file_lang:
        for line in content_lines[:2]:
            if not line.strip():
                continue
            m = COMMENT_PREFIX_RE.match(line)
            if m:
                raw_comment = m.group(1).strip()
                has_label = bool(re.match(r"^(?:file|path)\s*:\s*", raw_comment, flags=re.IGNORECASE))
                comment_body = re.sub(r"^(?:file|path)\s*:\s*", "", raw_comment, flags=re.IGNORECASE)
                c = clean_candidate(comment_body)
                if c and (has_label or "/" in c):
                    return _accept_path_for_language(c, language)
            break

    return None


def parse_markdown_blocks(text: str) -> list[tuple[str, list[str], list[str], bool]]:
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
            if indent <= 3 and stripped.startswith(fence_char * fence_len) and set(stripped.rstrip()) == {fence_char}:
                blocks.append((info_string, preceding_lines, content_lines, False))
                in_fence = False
                prose_since_last_block = []
            else:
                content_lines.append(line)

    if in_fence:
        blocks.append((info_string, preceding_lines, content_lines, True))

    return blocks


_HTML_LANG_CLASS_RE = re.compile(r"(?:^|\s)(?:language|lang)-([A-Za-z0-9_+-]+)(?:\s|$)")


class _ClipboardHTMLToMarkdown(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._in_pre = False
        self._pre_buf: list[str] = []
        self._pre_lang = ""
        self._skip_depth = 0

    @staticmethod
    def _extract_lang(attrs: list[tuple[str, str | None]]) -> str:
        for k, v in attrs:
            if k.lower() == "class" and v:
                m = _HTML_LANG_CLASS_RE.search(v)
                if m:
                    return m.group(1)
        return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"button", "svg", "style", "script"}:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        if t == "pre":
            self._in_pre = True
            self._pre_buf = []
            self._pre_lang = self._extract_lang(attrs)
        elif self._in_pre:
            if t == "br":
                self._pre_buf.append("\n")
            elif t == "code" and not self._pre_lang:
                self._pre_lang = self._extract_lang(attrs)
        else:
            if t in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                self._out.append(f"\n{'#' * int(t[1])} ")
            elif t == "code":
                self._out.append("`")
            elif t == "hr":
                self._out.append("\n---\n")
            elif t in {"p", "div", "li", "tr", "blockquote", "br"}:
                self._out.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"button", "svg", "style", "script"}:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if t == "pre" and self._in_pre:
            code = "".join(self._pre_buf).replace("\r\n", "\n").replace("\r", "\n")
            if code and not code.endswith("\n"):
                code += "\n"
            longest = max((len(m.group(0)) for m in re.finditer(r"`{3,}", code)), default=0)
            fence = "`" * max(3, longest + 1)
            self._out.append(f"\n{fence}{self._pre_lang}\n{code}{fence}\n")
            self._in_pre = False
            self._pre_buf = []
            self._pre_lang = ""
        elif self._in_pre:
            if t in {"div", "p"} and self._pre_buf and not self._pre_buf[-1].endswith("\n"):
                self._pre_buf.append("\n")
        else:
            if t == "code":
                self._out.append("`")
            elif t in {"h1", "h2", "h3", "h4", "h5", "h6", "p", "div", "li", "tr", "blockquote"}:
                self._out.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_pre:
            self._pre_buf.append(data)
        else:
            self._out.append(data)

    def get_markdown(self) -> str:
        return "".join(self._out)


def html_to_markdown(html_text: str) -> str:
    parser = _ClipboardHTMLToMarkdown()
    parser.feed(html_text)
    parser.close()
    return parser.get_markdown()


def wrap_unfenced_search_replace(text: str) -> str | None:
    """Wrap raw SEARCH/REPLACE hunks in synthetic fences if plain text lost markdown fences."""
    lines = text.splitlines()
    if not contains_search_replace(lines):
        return None

    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    in_hunk = False
    has_wrapped = False

    for ln in lines:
        if in_fence:
            stripped = ln.lstrip(" ")
            indent = len(ln) - len(stripped)
            if indent <= 3 and stripped.startswith(fence_char * fence_len) and set(stripped.rstrip()) == {fence_char}:
                in_fence = False
            out.append(ln)
            continue

        if not in_hunk:
            m = FENCE_OPEN_RE.match(ln)
            if m:
                fence = m.group(1)
                if not (fence[0] == "`" and "`" in m.group(2).strip()):
                    in_fence = True
                    fence_char = fence[0]
                    fence_len = len(fence)
                out.append(ln)
                continue

        if not in_hunk and SEARCH_MARKER_RE.match(ln):
            out.append("```")
            out.append(ln)
            in_hunk = True
            has_wrapped = True
        elif in_hunk and REPLACE_MARKER_RE.match(ln):
            out.append(ln)
            out.append("```")
            in_hunk = False
        else:
            out.append(ln)

    if in_hunk:
        out.append("```")
    return "\n".join(out) if has_wrapped else None


def detect_line_ending(raw_bytes: bytes) -> str:
    crlf = raw_bytes.count(b"\r\n")
    lf = raw_bytes.count(b"\n") - crlf
    return "\r\n" if crlf > lf else "\n"


def has_partial_markers(content: str) -> bool:
    return any(any(pat.match(line) for pat in PARTIAL_MARKERS) for line in content.splitlines())


def contains_search_replace(content_lines: list[str], is_markdown: bool = False) -> bool:
    if not is_markdown:
        return any(SEARCH_MARKER_RE.match(ln) for ln in content_lines)

    first_non_empty = next((ln for ln in content_lines if ln.strip()), "")
    if SEARCH_MARKER_RE.match(first_non_empty):
        return True

    in_fence = False
    fence_char = ""
    fence_len = 0
    for ln in content_lines:
        if not in_fence:
            m = FENCE_OPEN_RE.match(ln)
            if m:
                fence = m.group(1)
                if not (fence[0] == "`" and "`" in m.group(2).strip()):
                    in_fence = True
                    fence_char = fence[0]
                    fence_len = len(fence)
                    continue
            if SEARCH_MARKER_RE.match(ln):
                return True
        else:
            stripped = ln.lstrip(" ")
            indent = len(ln) - len(stripped)
            if indent <= 3 and stripped.startswith(fence_char * fence_len) and set(stripped.rstrip()) == {fence_char}:
                in_fence = False
    return False


def parse_search_replace_hunks(content_lines: list[str]) -> tuple[list[SearchReplaceHunk], str | None]:
    hunks: list[SearchReplaceHunk] = []
    state = "OUTSIDE"
    search_buf: list[str] = []
    replace_buf: list[str] = []
    stray_lines: list[str] = []

    for ln in content_lines:
        if state == "OUTSIDE":
            if SEARCH_MARKER_RE.match(ln):
                state = "SEARCH"
                search_buf = []
            elif SEP_MARKER_RE.match(ln) or REPLACE_MARKER_RE.match(ln):
                return [], f"Unexpected marker `{ln.strip()}` outside SEARCH block."
            elif ln.strip():
                stray_lines.append(ln)
        elif state == "SEARCH":
            if SEP_MARKER_RE.match(ln):
                state = "REPLACE"
                replace_buf = []
            elif SEARCH_MARKER_RE.match(ln) or REPLACE_MARKER_RE.match(ln):
                return [], f"Malformed SEARCH block before `{ln.strip()}`."
            else:
                search_buf.append(ln)
        elif state == "REPLACE":
            if REPLACE_MARKER_RE.match(ln):
                hunks.append(
                    SearchReplaceHunk(
                        search="\n".join(search_buf),
                        replace="\n".join(replace_buf),
                        search_lines=tuple(search_buf),
                        replace_lines=tuple(replace_buf),
                    )
                )
                state = "OUTSIDE"
            elif SEARCH_MARKER_RE.match(ln) or SEP_MARKER_RE.match(ln):
                return [], f"Malformed REPLACE block before `{ln.strip()}`."
            else:
                replace_buf.append(ln)

    if state != "OUTSIDE":
        return [], "Unclosed SEARCH/REPLACE block (missing `>>>>>>> REPLACE`)."
    if not hunks:
        return [], "No valid SEARCH/REPLACE hunks found."
    if stray_lines:
        return [], f"Unexpected non-empty text outside SEARCH/REPLACE markers ({len(stray_lines)} line(s))."
    return hunks, None


def find_closest_line_hint(file_text: str, search_text: str) -> str:
    file_lines = file_text.splitlines()
    search_lines = search_text.splitlines()
    if not file_lines or not search_lines:
        return ""

    win = len(search_lines)
    best_ratio = 0.0
    best_start = 0
    search_joined = "\n".join(ln.strip() for ln in search_lines)

    matcher = difflib.SequenceMatcher(None, "", search_joined)
    step = 1 if len(file_lines) <= 1500 else 2
    for i in range(0, max(1, len(file_lines) - win + 1), step):
        cand_joined = "\n".join(ln.strip() for ln in file_lines[i : i + win])
        matcher.set_seq1(cand_joined)
        if matcher.quick_ratio() < 0.45 or matcher.quick_ratio() <= best_ratio:
            continue
        ratio = matcher.ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_start = i

    if best_ratio < 0.45:
        return ""
    return f"closest region around lines {best_start + 1}-{min(len(file_lines), best_start + win)} ({int(best_ratio * 100)}% similar)"


def _split_content_lines(text: str) -> tuple[list[str], bool]:
    if not text:
        return [], False
    had_trailing_nl = text.endswith("\n")
    body = text[:-1] if had_trailing_nl else text
    return body.split("\n"), had_trailing_nl


def _join_content_lines(lines: list[str], had_trailing_nl: bool) -> str:
    if not lines:
        return ""
    return "\n".join(lines) + ("\n" if had_trailing_nl else "")


def apply_hunks_to_text(original_text: str, hunks: list[SearchReplaceHunk]) -> tuple[str | None, str | None]:
    """
    Apply SEARCH/REPLACE hunks sequentially.
    Returns (updated_text, error_message).
    """
    current = original_text

    for idx, hunk in enumerate(hunks, start=1):
        if not hunk.search.strip():
            return None, f"Hunk #{idx} has an empty SEARCH block; include unique surrounding context."

        cur_lines, had_trailing_nl = _split_content_lines(current)
        search_lines = list(hunk.search_lines) if hunk.search_lines is not None else hunk.search.split("\n")
        rep_lines = (
            list(hunk.replace_lines)
            if hunk.replace_lines is not None
            else ([] if hunk.replace == "" else hunk.replace.split("\n"))
        )
        n = len(search_lines)

        # Tier 1: Exact full-line slice match
        exact_matches = [i for i in range(len(cur_lines) - n + 1) if cur_lines[i : i + n] == search_lines]
        if len(exact_matches) == 1:
            pos = exact_matches[0]
            new_lines = cur_lines[:pos] + rep_lines + cur_lines[pos + n :]
            current = _join_content_lines(new_lines, had_trailing_nl or (not current and bool(new_lines)))
            continue
        if len(exact_matches) > 1:
            return (
                None,
                f"Hunk #{idx} SEARCH matched {len(exact_matches)} locations (ambiguous); include more surrounding context.",
            )

        # Tier 2: Line-by-line trailing-whitespace-normalized match
        norm_search = [ln.rstrip() for ln in search_lines]
        norm_cur = [ln.rstrip() for ln in cur_lines]
        fuzzy_matches = [i for i in range(len(norm_cur) - n + 1) if norm_cur[i : i + n] == norm_search]

        if len(fuzzy_matches) == 1:
            pos = fuzzy_matches[0]
            new_lines = cur_lines[:pos] + rep_lines + cur_lines[pos + n :]
            current = _join_content_lines(new_lines, had_trailing_nl or (not current and bool(new_lines)))
            continue
        if len(fuzzy_matches) > 1:
            return (
                None,
                f"Hunk #{idx} SEARCH matched {len(fuzzy_matches)} locations (ambiguous); include more surrounding context.",
            )

        hint = find_closest_line_hint(current, hunk.search)
        hint_suffix = f" ({hint})" if hint else ""
        return None, f"Hunk #{idx} SEARCH matched 0 times{hint_suffix}."

    return current, None


def count_line_delta(old_text: str, new_text: str) -> tuple[int, int]:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    added = sum(j2 - j1 for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag in {"insert", "replace"})
    removed = sum(i2 - i1 for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag in {"delete", "replace"})
    return added, removed


def build_plan(text: str, root: Path) -> list[ParsedBlock]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_blocks = parse_markdown_blocks(normalized)
    repo_index = build_repo_name_index(root)

    staged_content: dict[Path, str] = {}
    disk_content: dict[Path, str] = {}
    staged_le: dict[Path, str] = {}
    last_full_idx: dict[Path, int] = {}
    plan: list[ParsedBlock] = []

    for idx, (info, preceding, content_lines, truncated) in enumerate(raw_blocks, start=1):
        language = info.split()[0].split(":")[0] if info else ""
        raw_path = extract_path_for_block(info, language, preceding, content_lines)
        is_markdown = language.lower() in {"md", "markdown", "mdx"} or (
            raw_path is not None and raw_path.lower().endswith((".md", ".markdown", ".mdx"))
        )
        is_patch_mode = contains_search_replace(content_lines, is_markdown=is_markdown)
        mode = "PATCH" if is_patch_mode else "FULL"
        body = ("\n".join(content_lines) + "\n") if content_lines else ""

        if truncated:
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=None,
                    rel_display=raw_path or "<unknown>",
                    language=language,
                    mode=mode,
                    content=body,
                    truncated=True,
                    status="TRUNCATED",
                    note="Unclosed code fence (AI output cut off)",
                    error_detail=f"Code block #{idx} ({raw_path or 'unknown file'}) was truncated before closing fence.",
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
                    mode=mode,
                    content=body,
                    truncated=False,
                    status="NO_PATH",
                    note=f"{len(content_lines)} lines; skipped",
                    selected=False,
                )
            )
            continue

        note_parts: list[str] = []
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
                        mode=mode,
                        content=body,
                        truncated=False,
                        status="AMBIGUOUS",
                        note=f"Matches {len(matches)} files in repo",
                        error_detail=f"Path `{raw_path}` is ambiguous ({len(matches)} matches); specify full repo-relative path.",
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
                        mode=mode,
                        content=body,
                        truncated=False,
                        status="AMBIGUOUS",
                        note="No directory given and not in repo",
                        error_detail=f"Path `{raw_path}` not found; provide full repo-relative path for new files.",
                        selected=False,
                    )
                )
                continue
        else:
            rel_candidate = Path(raw_path)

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
                    mode=mode,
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
                    mode=mode,
                    content=body,
                    truncated=False,
                    status="UNSAFE",
                    note="Refusing to write inside .git",
                    selected=False,
                )
            )
            continue

        rel_display = rel_from_root.as_posix()

        if target.exists() and target.is_dir():
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=None,
                    rel_display=rel_display,
                    language=language,
                    mode=mode,
                    content="",
                    truncated=False,
                    status="UNSAFE",
                    note="Target path is a directory",
                    error_detail=f"`{rel_display}` is a directory on disk.",
                    selected=False,
                )
            )
            continue

        # --- PATCH MODE (SEARCH / REPLACE) ---
        if is_patch_mode:
            if target not in staged_content:
                if not target.exists():
                    plan.append(
                        ParsedBlock(
                            index=idx,
                            raw_path=raw_path,
                            resolved_path=target,
                            rel_display=rel_display,
                            language=language,
                            mode="PATCH",
                            content="",
                            truncated=False,
                            status="PATCH_FAIL",
                            note="Target file does not exist for PATCH",
                            error_detail=f"`{rel_display}` does not exist on disk; cannot apply SEARCH/REPLACE.",
                            selected=False,
                        )
                    )
                    continue
                if is_binary_file(target):
                    plan.append(
                        ParsedBlock(
                            index=idx,
                            raw_path=raw_path,
                            resolved_path=target,
                            rel_display=rel_display,
                            language=language,
                            mode="PATCH",
                            content="",
                            truncated=False,
                            status="PATCH_FAIL",
                            note="Target appears to be a binary file",
                            error_detail=f"`{rel_display}` appears to be binary; cannot apply SEARCH/REPLACE.",
                            selected=False,
                        )
                    )
                    continue
                raw_existing = target.read_bytes()
                try:
                    decoded_existing = raw_existing.decode("utf-8")
                except UnicodeDecodeError:
                    plan.append(
                        ParsedBlock(
                            index=idx,
                            raw_path=raw_path,
                            resolved_path=target,
                            rel_display=rel_display,
                            language=language,
                            mode="PATCH",
                            content="",
                            truncated=False,
                            status="PATCH_FAIL",
                            note="Target file is not valid UTF-8",
                            error_detail=f"`{rel_display}` is not valid UTF-8; refusing to patch to avoid encoding corruption.",
                            selected=False,
                        )
                    )
                    continue
                staged_le[target] = detect_line_ending(raw_existing)
                existing_norm = decoded_existing.replace("\r\n", "\n").replace("\r", "\n")
                disk_content[target] = existing_norm
                staged_content[target] = existing_norm

            hunks, parse_err = parse_search_replace_hunks(content_lines)
            if parse_err:
                plan.append(
                    ParsedBlock(
                        index=idx,
                        raw_path=raw_path,
                        resolved_path=target,
                        rel_display=rel_display,
                        language=language,
                        mode="PATCH",
                        content="",
                        truncated=False,
                        status="PATCH_FAIL",
                        note=parse_err,
                        error_detail=f"In `{rel_display}`: {parse_err}",
                        selected=False,
                    )
                )
                continue

            base_text = staged_content[target]
            new_text, apply_err = apply_hunks_to_text(base_text, hunks)
            if apply_err or new_text is None:
                plan.append(
                    ParsedBlock(
                        index=idx,
                        raw_path=raw_path,
                        resolved_path=target,
                        rel_display=rel_display,
                        language=language,
                        mode="PATCH",
                        content="",
                        truncated=False,
                        status="PATCH_FAIL",
                        note=apply_err or "Patch failed",
                        error_detail=f"In `{rel_display}`: {apply_err}",
                        hunk_count=len(hunks),
                        selected=False,
                    )
                )
                continue

            if new_text == base_text:
                plan.append(
                    ParsedBlock(
                        index=idx,
                        raw_path=raw_path,
                        resolved_path=target,
                        rel_display=rel_display,
                        language=language,
                        mode="PATCH",
                        content=new_text,
                        truncated=False,
                        status="SAME",
                        note="Patch makes no net change",
                        hunk_count=len(hunks),
                        line_ending=staged_le[target],
                        selected=False,
                    )
                )
                continue

            staged_content[target] = new_text
            merged_prev = False
            for prev in plan:
                if prev.resolved_path == target and prev.selected:
                    prev.selected = False
                    prev.note = (prev.note + f"; merged into #{idx}").lstrip("; ")
                    merged_prev = True

            baseline = disk_content.get(target, base_text)
            added, removed = count_line_delta(baseline, new_text)
            note_parts.append(f"{len(hunks)} hunk(s)")
            if merged_prev:
                note_parts.append("cumulative")
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=target,
                    rel_display=rel_display,
                    language=language,
                    mode="PATCH",
                    content=new_text,
                    truncated=False,
                    status="PATCH",
                    note=", ".join(note_parts),
                    hunk_count=len(hunks),
                    line_ending=staged_le[target],
                    added_lines=added,
                    removed_lines=removed,
                    selected=True,
                )
            )
            continue

        # --- FULL FILE MODE ---
        if not target.exists():
            if target in last_full_idx:
                prev_idx = last_full_idx[target]
                note_parts.append(f"supersedes #{prev_idx}")
            for prev in plan:
                if prev.resolved_path == target and prev.selected:
                    prev.selected = False
                    prev.note = (prev.note + f"; superseded by #{idx}").lstrip("; ")
            last_full_idx[target] = idx

            disk_content.setdefault(target, "")
            staged_content[target] = body
            staged_le[target] = "\n"
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=target,
                    rel_display=rel_display,
                    language=language,
                    mode="FULL",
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
        disk_content.setdefault(target, existing_norm)

        if existing_norm == body:
            plan.append(
                ParsedBlock(
                    index=idx,
                    raw_path=raw_path,
                    resolved_path=target,
                    rel_display=rel_display,
                    language=language,
                    mode="FULL",
                    content=body,
                    truncated=False,
                    status="SAME",
                    note="Identical to disk",
                    line_ending=existing_le,
                    selected=False,
                )
            )
            continue

        if target in last_full_idx:
            prev_idx = last_full_idx[target]
            note_parts.append(f"supersedes #{prev_idx}")
        for prev in plan:
            if prev.resolved_path == target and prev.selected:
                prev.selected = False
                prev.note = (prev.note + f"; superseded by #{idx}").lstrip("; ")
        last_full_idx[target] = idx

        old_lines = existing_norm.splitlines()
        new_lines = body.splitlines()
        added, removed = count_line_delta(existing_norm, body)
        if added == 0 and removed == 0:
            note_parts.append("trailing newline")

        partial_reasons: list[str] = []
        if has_partial_markers(body):
            partial_reasons.append("contains '... existing' placeholder")
        if len(old_lines) > 30 and len(new_lines) < len(old_lines) * 0.35:
            partial_reasons.append(f"shrank {len(old_lines)}->{len(new_lines)} lines")

        status = "WARN_PARTIAL" if partial_reasons else "UPDATE"
        if partial_reasons:
            note_parts.extend(partial_reasons)

        staged_content[target] = body
        staged_le[target] = existing_le

        plan.append(
            ParsedBlock(
                index=idx,
                raw_path=raw_path,
                resolved_path=target,
                rel_display=rel_display,
                language=language,
                mode="FULL",
                content=body,
                truncated=False,
                status=status,
                note=", ".join(note_parts),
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
        "PATCH": "[bold blue]PATCH[/]",
        "UPDATE": "[bold cyan]UPDATE[/]",
        "SAME": "[dim]SAME[/]",
        "WARN_PARTIAL": "[bold yellow]PARTIAL?[/]",
        "PATCH_FAIL": "[bold red]PATCH_FAIL[/]",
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
        elif item.status in {"PATCH", "UPDATE", "WARN_PARTIAL"}:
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
        console.print(f"[dim]Ignored {skipped_no_path} non-file code block(s) (use -v to list).[/]")


def apply_selection_command(plan: list[ParsedBlock], expr: str) -> None:
    expr = expr.strip()
    if not expr:
        return
    exclude_mode = expr.startswith(("!", "-"))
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

    writable = {"NEW", "PATCH", "UPDATE", "WARN_PARTIAL"}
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
        existed_before = item.resolved_path.exists()
        try:
            item.resolved_path.parent.mkdir(parents=True, exist_ok=True)
            out_text = item.content.replace("\n", item.line_ending)
            item.resolved_path.write_bytes(out_text.encode("utf-8"))
        except OSError as exc:
            console.print(f"[bold red]Failed to write {item.rel_display}:[/] {exc}")
            continue
        if not existed_before:
            created += 1
        else:
            updated += 1
    return created, updated, skipped_warnings


def build_error_feedback(plan: list[ParsedBlock]) -> str:
    errors = [b for b in plan if b.error_detail]
    lines = ["Some changes from your last response could not be applied locally:\n"]
    for b in errors:
        lines.append(f"- {b.error_detail}")
    lines.append(
        "\nPlease resend only the failed file edits (using exact SEARCH lines with a bit more context, or a complete file block)."
    )
    return "\n".join(lines)


def read_input(source: str | None) -> str:
    if source == "-":
        return sys.stdin.read()
    if source is not None:
        return Path(source).read_text(encoding="utf-8", errors="replace")
    return read_text()


def cmd_apply(
    root: Path,
    source: str | None,
    dry_run: bool,
    yes: bool,
    no_warnings: bool,
    verbose: bool,
) -> int:
    git_status = run_git(["status", "--porcelain"], root)
    if git_status is not None and git_status.returncode == 0 and git_status.stdout.strip():
        console.print("[yellow]Notice: git working tree already has uncommitted changes.[/]")

    raw_text = read_input(source)
    if not raw_text.strip():
        console.print("[yellow]Clipboard/input is empty.[/]")
        return 1

    plan = build_plan(raw_text, root)
    has_actionable = any(b.status != "NO_PATH" for b in plan)

    if not has_actionable:
        wrapped = wrap_unfenced_search_replace(raw_text)
        if wrapped:
            wrapped_plan = build_plan(wrapped, root)
            if any(b.status != "NO_PATH" for b in wrapped_plan):
                plan = wrapped_plan
                has_actionable = True
                console.print("[dim]Parsed unfenced SEARCH/REPLACE block(s).[/]")

    if not has_actionable and source is None:
        html_clip = read_html_clipboard()
        if html_clip:
            md_from_html = html_to_markdown(html_clip)
            html_plan = build_plan(md_from_html, root)
            if any(b.status != "NO_PATH" for b in html_plan):
                plan = html_plan
                console.print("[dim]Extracted code blocks from clipboard HTML Format.[/]")

    if not plan:
        console.print("[yellow]No markdown code blocks found in input.[/]")
        return 1

    if no_warnings:
        for item in plan:
            if item.status == "WARN_PARTIAL":
                item.selected = False

    render_table(plan, show_no_path=verbose)

    error_items = [b for b in plan if b.error_detail]
    if error_items:
        console.print(
            f"[bold red]{len(error_items)} block(s) had errors[/] (press [bold]e[/] to copy an error report for the AI)."
        )

    writable_any = any(b.status in {"NEW", "PATCH", "UPDATE", "WARN_PARTIAL"} for b in plan)
    if not writable_any:
        if error_items and not dry_run and not yes:
            try:
                choice = (
                    console.input("\n[bold]Copy error report to clipboard for the AI?[/] \\[e] / \\[n]o: ")
                    .strip()
                    .lower()
                )
            except EOFError:
                choice = "n"
            if choice in {"e", "err", "error"}:
                write_text(build_error_feedback(plan))
                console.print("[cyan]Copied error report to clipboard.[/]")
                return 1
        console.print("[dim]Nothing to write.[/]")
        return 1 if error_items else 0

    if dry_run:
        return 1 if error_items else 0

    if yes:
        selected_count = sum(1 for b in plan if b.selected)
        if selected_count == 0:
            console.print("[dim]No files selected to write.[/]")
            return 1 if error_items else 0
        created, updated, _ = write_selected(plan, include_warnings=not no_warnings)
        console.print(f"[bold green]Done:[/] {created} created, {updated} updated.")
        return 1 if error_items else 0

    while True:
        selected_count = sum(1 for b in plan if b.selected)
        selected_warnings = sum(1 for b in plan if b.selected and b.status == "WARN_PARTIAL")
        non_warning_selected = selected_count - selected_warnings

        warn_suffix = f" [yellow](incl. {selected_warnings} warning)[/]" if selected_warnings else ""
        prompt = f"\n[bold]Apply {selected_count} selected file(s){warn_suffix}?[/] \\[Y]es"
        if selected_warnings:
            prompt += " / \\[o]nly non-warnings"
        prompt += " / \\[s]elect"
        if error_items:
            prompt += " / \\[e]rrors to clipboard"
        prompt += " / \\[n]o: "

        try:
            choice = console.input(prompt).strip().lower()
        except EOFError:
            console.print("[dim]Cancelled. No files written.[/]")
            return 0
        if choice in {"n", "no", "q", "quit"}:
            console.print("[dim]Cancelled. No files written.[/]")
            return 0
        if choice in {"", "y", "yes"}:
            if selected_count == 0:
                console.print("[yellow]Nothing selected. Use \\[s]elect or \\[n]o to cancel.[/]")
                continue
            created, updated, _ = write_selected(plan, include_warnings=True)
            console.print(f"[bold green]Done:[/] {created} created, {updated} updated.")
            return 0
        if choice in {"o", "only"} and selected_warnings:
            if non_warning_selected == 0:
                console.print("[yellow]No non-warning files selected. Use \\[s]elect or \\[n]o to cancel.[/]")
                continue
            created, updated, skipped_w = write_selected(plan, include_warnings=False)
            console.print(f"[bold green]Done:[/] {created} created, {updated} updated ({skipped_w} warning skipped).")
            return 0
        if choice in {"e", "err", "error"} and error_items:
            write_text(build_error_feedback(plan))
            console.print("[cyan]Copied error report to clipboard.[/]")
            continue
        if choice in {"s", "select"}:
            try:
                expr = console.input("Enter indices (e.g. '1,2,4-6' or '!3' to exclude): ")
            except EOFError:
                continue
            try:
                apply_selection_command(plan, expr)
                render_table(plan, show_no_path=verbose)
            except ValueError:
                console.print("[red]Invalid selection format.[/]")
            continue

        console.print("[dim]Unrecognized option.[/]")
