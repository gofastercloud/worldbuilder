#!/usr/bin/env python3
"""Deterministic, stdlib-only structural repo mapper and ticket context packer.

Provides:
  outline <file>          Extract symbol:start-end ranges (AST for .py, regex for TS/JS/Go/Rust/MD)
  map [--budget 1500]     Build/cache a token-budgeted repo symbol map in .agency/repomap.txt
  pack <N>                Fetch ticket #N, strip noisy metadata, and pack ticket + map + outlines

Stdlib only, Python 3.9+ compatible.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SUPPORTED_EXTENSIONS = (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".md")
IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".agency",
        "node_modules",
        "dist",
        "build",
        "target",
    }
)
_CONTROL_FLOW_KEYWORDS = frozenset(
    {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "return",
        "else",
        "do",
        "try",
        "finally",
        "with",
        "typeof",
        "delete",
        "void",
        "throw",
        "await",
        "new",
    }
)
_CHARS_PER_TOKEN = 4
MAX_SYMBOLS_PER_FILE = 8

# --- Regex patterns for non-Python languages ---

_JS_TS_CLASS_RE = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")
_JS_TS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\*?\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\("
)
_JS_TS_IFACE_RE = re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)")
_JS_TS_TYPE_RE = re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*=")
_JS_TS_ENUM_RE = re.compile(r"^\s*(?:export\s+)?(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)")
_JS_TS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*"
    r"(?:(?:async\s+)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=>|(?:async\s+)?function\b)"
)
_JS_TS_METHOD_RE = re.compile(
    r"^\s+(?:(?:public|private|protected|static|async|readonly|override|get|set)\s+)*"
    r"([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\([^)]*\)\s*(?::[^{;]+)?\{"
)

_GO_TYPE_RE = re.compile(r"^type\s+([A-Za-z_]\w*)\b")
_GO_METHOD_RE = re.compile(r"^func\s+\(\s*(?:[A-Za-z_]\w*\s+)?\*?([A-Za-z_]\w*)\s*\)\s*([A-Za-z_]\w*)\s*\(")
_GO_FUNC_RE = re.compile(r"^func\s+([A-Za-z_]\w*)\s*(?:\[[^\]]*\])?\(")

_RS_MOD_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*\{")
_RS_TYPE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)")
_RS_IMPL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?impl(?:<[^>]*>)?\s+"
    r"(?:([A-Za-z_][\w:<>]*)\s+for\s+)?([A-Za-z_][\w:<>]*)"
)
_RS_FN_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?"
    r"(?:extern\s+(?:\"[^\"]+\"\s+)?)?fn\s+([A-Za-z_]\w*)"
)

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_MD_FENCE_RE = re.compile(r"^\s*(```+|~~~+)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


@dataclass(frozen=True)
class SymbolSpan:
    """Line range for an extracted symbol."""

    symbol: str
    start: int
    end: int

    def format(self) -> str:
        return f"{self.symbol}:{self.start}-{self.end}"


def estimate_tokens(text: str) -> int:
    """Estimate token count using ~4 characters per token."""
    if not text:
        return 0
    return (len(text) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN


def _truncate_to_chars(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 3:
        return text[:max_chars]
    return text[: max_chars - 3].rstrip() + "..."


def _has_brace_before_semicolon(lines: list[str], start_idx: int) -> bool:
    """Return True if a declaration starting at start_idx opens '{' before ';'."""
    for idx in range(start_idx, len(lines)):
        for ch in lines[idx]:
            if ch == "{":
                return True
            if ch == ";":
                return False
    return False


def _find_brace_end(lines: list[str], start_idx: int) -> int:
    """Return the 1-based closing line for a brace-delimited block starting at start_idx."""
    depth = 0
    seen_open = False
    in_block_comment = False

    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        i = 0
        n = len(line)
        in_str: str | None = None
        escaped = False

        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""

            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue

            if in_str is not None:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_str:
                    in_str = None
                i += 1
                continue

            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch in ('"', "'", "`"):
                in_str = ch
                i += 1
                continue
            if ch == ";" and not seen_open:
                return idx + 1
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
            i += 1

    return len(lines) if seen_open else start_idx + 1


def _extract_python_ast(text: str) -> list[SymbolSpan]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []

    spans: list[SymbolSpan] = []

    def _visit_body(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}.{node.name}" if prefix else node.name
                end = getattr(node, "end_lineno", None) or node.lineno
                spans.append(SymbolSpan(symbol=qual, start=node.lineno, end=end))
                _visit_body(node.body, qual)

    _visit_body(tree.body, "")
    return spans


def _extract_js_ts(lines: list[str]) -> list[SymbolSpan]:
    spans: list[SymbolSpan] = []
    containers: list[tuple[str, int]] = []

    for idx, line in enumerate(lines):
        lineno = idx + 1
        while containers and containers[-1][1] < lineno:
            containers.pop()

        if m := _JS_TS_CLASS_RE.match(line):
            name = m.group(1)
            end = _find_brace_end(lines, idx)
            qual = f"{containers[-1][0]}.{name}" if containers else name
            spans.append(SymbolSpan(symbol=qual, start=lineno, end=end))
            containers.append((qual, end))
            continue

        if m := _JS_TS_FUNC_RE.match(line):
            name = m.group(1)
            end = _find_brace_end(lines, idx)
            spans.append(SymbolSpan(symbol=name, start=lineno, end=end))
            continue

        if m := _JS_TS_IFACE_RE.match(line):
            name = m.group(1)
            end = _find_brace_end(lines, idx)
            spans.append(SymbolSpan(symbol=name, start=lineno, end=end))
            continue

        if m := _JS_TS_TYPE_RE.match(line):
            name = m.group(1)
            end = _find_brace_end(lines, idx) if "{" in line else lineno
            spans.append(SymbolSpan(symbol=name, start=lineno, end=end))
            continue

        if m := _JS_TS_ENUM_RE.match(line):
            name = m.group(1)
            end = _find_brace_end(lines, idx)
            spans.append(SymbolSpan(symbol=name, start=lineno, end=end))
            continue

        if m := _JS_TS_ARROW_RE.match(line):
            name = m.group(1)
            end = _find_brace_end(lines, idx)
            spans.append(SymbolSpan(symbol=name, start=lineno, end=end))
            continue

        if containers and (m := _JS_TS_METHOD_RE.match(line)):
            name = m.group(1)
            if name not in _CONTROL_FLOW_KEYWORDS:
                end = _find_brace_end(lines, idx)
                spans.append(SymbolSpan(symbol=f"{containers[-1][0]}.{name}", start=lineno, end=end))

    return spans


def _extract_go(lines: list[str]) -> list[SymbolSpan]:
    spans: list[SymbolSpan] = []
    for idx, line in enumerate(lines):
        lineno = idx + 1
        if m := _GO_METHOD_RE.match(line):
            name = f"{m.group(1)}.{m.group(2)}"
            spans.append(SymbolSpan(symbol=name, start=lineno, end=_find_brace_end(lines, idx)))
        elif m := _GO_FUNC_RE.match(line):
            spans.append(SymbolSpan(symbol=m.group(1), start=lineno, end=_find_brace_end(lines, idx)))
        elif m := _GO_TYPE_RE.match(line):
            end = _find_brace_end(lines, idx) if "{" in line else lineno
            spans.append(SymbolSpan(symbol=m.group(1), start=lineno, end=end))
    return spans


def _extract_rust(lines: list[str]) -> list[SymbolSpan]:
    spans: list[SymbolSpan] = []
    impl_stack: list[tuple[str, int]] = []

    for idx, line in enumerate(lines):
        lineno = idx + 1
        while impl_stack and impl_stack[-1][1] < lineno:
            impl_stack.pop()

        if m := _RS_MOD_RE.match(line):
            spans.append(SymbolSpan(symbol=m.group(1), start=lineno, end=_find_brace_end(lines, idx)))
            continue

        if m := _RS_TYPE_RE.match(line):
            end = _find_brace_end(lines, idx) if "{" in line else lineno
            spans.append(SymbolSpan(symbol=m.group(1), start=lineno, end=end))
            continue

        if m := _RS_IMPL_RE.match(line):
            trait_part, target_part = m.group(1), m.group(2)
            label = f"impl {trait_part} for {target_part}" if trait_part else f"impl {target_part}"
            end = _find_brace_end(lines, idx)
            spans.append(SymbolSpan(symbol=label, start=lineno, end=end))
            impl_stack.append((label, end))
            continue

        # Skip bodyless declarations (e.g. trait method prototypes ending in ';').
        if (m := _RS_FN_RE.match(line)) and _has_brace_before_semicolon(lines, idx):
            fn_name = m.group(1)
            end = _find_brace_end(lines, idx)
            qual = f"{impl_stack[-1][0]}.{fn_name}" if impl_stack else fn_name
            spans.append(SymbolSpan(symbol=qual, start=lineno, end=end))

    return spans


def _extract_markdown(lines: list[str]) -> list[SymbolSpan]:
    headings: list[tuple[int, str, int]] = []
    fence_marker: str | None = None

    for idx, line in enumerate(lines):
        lineno = idx + 1
        if fence_match := _MD_FENCE_RE.match(line):
            marker = fence_match.group(1)
            if fence_marker is None:
                fence_marker = marker[0]
            elif marker[0] == fence_marker:
                fence_marker = None
            continue
        if fence_marker is not None:
            continue

        if m := _MD_HEADING_RE.match(line):
            headings.append((len(m.group(1)), m.group(2).strip(), lineno))

    total_lines = len(lines)
    spans: list[SymbolSpan] = []
    for i, (level, title, start) in enumerate(headings):
        end = total_lines
        for next_level, _next_title, next_start in headings[i + 1 :]:
            if next_level <= level:
                end = next_start - 1
                break
        spans.append(SymbolSpan(symbol=title, start=start, end=max(start, end)))
    return spans


def extract_outline(path: Path) -> list[SymbolSpan]:
    """Extract symbol:start-end spans for a supported source or Markdown file."""
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    if ext == ".py":
        return _extract_python_ast(text)
    lines = text.splitlines()
    if ext in (".ts", ".tsx", ".js", ".jsx"):
        return _extract_js_ts(lines)
    if ext == ".go":
        return _extract_go(lines)
    if ext == ".rs":
        return _extract_rust(lines)
    if ext == ".md":
        return _extract_markdown(lines)
    return []


# --- Repository discovery, formatting, and SHA-keyed caching ---


def _run_cmd(cmd: list[str], cwd: Path, timeout: int = 15) -> str:
    try:
        res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"{cmd[0]} failed: {exc}") from exc
    if res.returncode != 0:
        detail = (res.stderr.strip() or res.stdout.strip() or "non-zero exit").splitlines()[-1]
        raise RuntimeError(f"{cmd[0]}: {detail[:120]}")
    return res.stdout


def resolve_repo_root(start: Path | None = None) -> Path:
    """Resolve the git repository root from start (or cwd), falling back to start."""
    base = (start or Path.cwd()).resolve()
    try:
        top = _run_cmd(["git", "rev-parse", "--show-toplevel"], base).strip()
        if top:
            return Path(top).resolve()
    except RuntimeError:
        pass
    return base


def _head_sha(repo_root: Path) -> str:
    try:
        sha = _run_cmd(["git", "rev-parse", "HEAD"], repo_root).strip()
        return sha or "NO_HEAD"
    except RuntimeError:
        return "NO_HEAD"


def _is_test_relpath(rel: str) -> bool:
    p = Path(rel)
    parts = p.parts
    name = p.name
    return (
        "tests" in parts
        or "test" in parts
        or "__tests__" in parts
        or name.startswith("test_")
        or "_test." in name
        or ".test." in name
        or ".spec." in name
    )


def list_repo_files(repo_root: Path) -> list[str]:
    """Return sorted relative POSIX paths for supported files in the repository."""
    candidates: list[str] = []
    try:
        out = _run_cmd(["git", "ls-files", "-z"], repo_root)
        candidates = [entry for entry in out.split("\0") if entry]
    except RuntimeError:
        for root, dirs, files in os.walk(repo_root):
            dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS and not d.startswith("."))
            root_path = Path(root)
            for fname in sorted(files):
                fpath = root_path / fname
                if fpath.is_file() and not fpath.is_symlink():
                    candidates.append(fpath.relative_to(repo_root).as_posix())

    filtered: list[str] = []
    for rel in candidates:
        p = Path(rel)
        if p.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        if any(part in IGNORED_DIRS for part in p.parts[:-1]):
            continue
        full = repo_root / rel
        if full.is_file() and not full.is_symlink():
            filtered.append(rel)

    filtered.sort(key=lambda r: (1 if r.endswith(".md") else 0, 1 if _is_test_relpath(r) else 0, r))
    return filtered


def _format_file_entry(
    rel: str,
    spans: list[SymbolSpan],
    *,
    max_symbols: int | None = MAX_SYMBOLS_PER_FILE,
) -> str:
    if not spans:
        return rel
    if max_symbols is not None and max_symbols > 0 and len(spans) > max_symbols:
        shown = ", ".join(s.format() for s in spans[:max_symbols])
        return f"{rel}: {shown}, +{len(spans) - max_symbols}"
    return f"{rel}: {', '.join(s.format() for s in spans)}"


def _fit_entry_to_chars(
    rel: str,
    spans: list[SymbolSpan],
    max_chars: int,
    *,
    max_symbols: int | None = MAX_SYMBOLS_PER_FILE,
) -> str | None:
    if max_chars < len(rel):
        return None
    full = _format_file_entry(rel, spans, max_symbols=max_symbols)
    if len(full) <= max_chars:
        return full
    if not spans:
        return rel

    capped_spans = (
        spans[:max_symbols]
        if max_symbols is not None and max_symbols > 0 and len(spans) > max_symbols
        else spans
    )
    prefix = f"{rel}: "
    parts: list[str] = []
    used = len(prefix)
    for idx, span in enumerate(capped_spans):
        piece = span.format()
        sep = ", " if parts else ""
        omitted_after = len(spans) - (idx + 1)
        suffix = f", +{omitted_after}" if omitted_after > 0 else ""
        if used + len(sep) + len(piece) + len(suffix) > max_chars:
            break
        parts.append(sep + piece)
        used += len(sep) + len(piece)
    if not parts:
        return rel
    omitted = len(spans) - len(parts)
    return prefix + "".join(parts) + (f", +{omitted}" if omitted > 0 else "")


def _build_map_body(repo_root: Path, budget: int) -> str:
    if budget <= 0:
        return ""
    # Reserve 1 byte for trailing newline printed by CLI.
    max_chars = max(0, budget * _CHARS_PER_TOKEN - 1)
    if max_chars == 0:
        return ""

    files = list_repo_files(repo_root)
    lines: list[str] = []
    used = 0

    for rel in files:
        spans = extract_outline(repo_root / rel)
        sep_len = 1 if lines else 0
        remaining = max_chars - used - sep_len
        if remaining <= 0:
            break
        entry = _fit_entry_to_chars(rel, spans, remaining)
        if entry is None:
            break
        lines.append(entry)
        used += sep_len + len(entry)

    return "\n".join(lines)


def _write_atomic(dst: Path, content: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=dst.parent, prefix=f".{dst.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, dst)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def load_or_build_map(
    repo_root: Path,
    *,
    budget: int = 1500,
    use_cache: bool = True,
) -> tuple[str, bool]:
    """Return (repo_map_text, cache_hit), caching by HEAD commit SHA in .agency/repomap.txt."""
    sha = _head_sha(repo_root)
    agency_dir = repo_root / ".agency"
    cache_path = agency_dir / "repomap.txt"
    expected_header = f"# repomap sha={sha} budget={budget}"

    if (
        use_cache
        and sha != "NO_HEAD"
        and cache_path.is_file()
        and not cache_path.is_symlink()
        and not agency_dir.is_symlink()
    ):
        try:
            raw = cache_path.read_text(encoding="utf-8")
            first_nl = raw.find("\n")
            if first_nl != -1 and raw[:first_nl] == expected_header:
                return raw[first_nl + 1 :], True
        except OSError:
            pass

    body = _build_map_body(repo_root, budget)

    if not agency_dir.is_symlink():
        agency_dir.mkdir(parents=True, exist_ok=True)
        if not cache_path.is_symlink():
            _write_atomic(cache_path, f"{expected_header}\n{body}")

    return body, False


# --- Ticket fetching, metadata stripping, and context packing ---


def _parse_gh_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    try:
        parsed = json.loads(text)
    except ValueError:
        idx = text.find("{")
        if idx == -1:
            raise
        parsed = json.loads(text[idx:])
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object from issue view")
    return parsed


def fetch_issue(ticket: int, repo_root: Path) -> dict[str, Any]:
    """Fetch issue JSON using agent-gh (preferred) or gh."""
    gh_bin = shutil.which("agent-gh") or shutil.which("gh")
    if not gh_bin:
        raise RuntimeError("Neither agent-gh nor gh found on PATH")
    raw = _run_cmd(
        [gh_bin, "issue", "view", str(ticket), "--json", "number,title,body,labels"],
        repo_root,
        timeout=20,
    )
    return _parse_gh_json(raw)


def _clean_issue_body(body: str) -> str:
    cleaned = body.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _extract_label_names(raw_labels: Any) -> list[str]:
    if not isinstance(raw_labels, list):
        return []
    names: list[str] = []
    for item in raw_labels:
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("name")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return names


def parse_expected_files(body: str) -> list[str]:
    """Extract relative file paths from an 'Expected files' section in ticket markdown."""
    lines = body.replace("\r\n", "\n").splitlines()
    in_section = False
    paths: list[str] = []
    seen: set[str] = set()

    for line in lines:
        heading = _MD_HEADING_RE.match(line)
        if heading:
            title = heading.group(2).strip().lower()
            if in_section:
                break
            if title == "expected files":
                in_section = True
            continue
        if not in_section:
            continue

        stripped = line.strip()
        if not stripped:
            continue
        item = re.sub(r"^(?:[-*•]|\d+\.)\s+", "", stripped)
        if item == stripped and not stripped.startswith("`"):
            continue
        if "`" in item:
            m = re.search(r"`([^`]+)`", item)
            candidate = m.group(1).strip() if m else item.strip("` ")
        else:
            candidate = item.split()[0].strip()

        candidate = candidate.rstrip(",;")
        if candidate and candidate not in seen:
            seen.add(candidate)
            paths.append(candidate)

    return paths


def _safe_rel_path(repo_root: Path, rel: str) -> Path | None:
    if not rel or os.path.isabs(rel):
        return None
    root_resolved = repo_root.resolve()
    target = (root_resolved / rel).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError:
        return None
    return target


def find_matching_tests(expected_files: list[str], repo_files: list[str]) -> list[str]:
    """Find matching test file paths in repo_files for the given expected files."""
    expected_set = set(expected_files)
    matched: list[str] = []
    seen: set[str] = set()

    for rel in expected_files:
        if _is_test_relpath(rel):
            continue
        p = Path(rel)
        stem = p.stem
        ext = p.suffix.lower()
        target_names: set[str] = set()
        if ext == ".py":
            target_names.update({f"test_{stem}.py", f"{stem}_test.py"})
        elif ext in (".ts", ".tsx", ".js", ".jsx"):
            for e in (".ts", ".tsx", ".js", ".jsx"):
                target_names.update({f"{stem}.test{e}", f"{stem}.spec{e}"})
        elif ext == ".go":
            target_names.add(f"{stem}_test.go")
        elif ext == ".rs":
            target_names.update({f"{stem}.rs", f"test_{stem}.rs", f"{stem}_test.rs"})

        for candidate in repo_files:
            if candidate in expected_set or candidate in seen:
                continue
            cp = Path(candidate)
            if cp.name in target_names and (_is_test_relpath(candidate) or cp.parent == p.parent):
                seen.add(candidate)
                matched.append(candidate)

    return matched


def _normalise_ticket_number(ticket: int | str) -> int:
    raw = str(ticket).strip().lstrip("#")
    if not raw.isdigit():
        raise ValueError(f"Invalid ticket number: {ticket!r}")
    return int(raw)


def pack_ticket(
    ticket: int | str,
    repo_root: Path,
    *,
    budget: int = 2400,
    issue_data: dict[str, Any] | None = None,
) -> str:
    """Build a compact (<2,500 tokens by default) bundle for implementer turn 1."""
    num = _normalise_ticket_number(ticket)
    issue = issue_data if issue_data is not None else fetch_issue(num, repo_root)

    title = str(issue.get("title") or "").strip()
    labels = _extract_label_names(issue.get("labels"))
    body = _clean_issue_body(str(issue.get("body") or ""))

    max_chars = max(0, budget * _CHARS_PER_TOKEN - 1)
    header_lines = [f"# #{num}: {title}".strip()]
    if labels:
        header_lines.append(f"Labels: {', '.join(labels)}")
    header = "\n".join(header_lines)

    # Reserve room for outlines and repo map when body is large.
    max_body_chars = max(200, int(max_chars * 0.55))
    trimmed_body = _truncate_to_chars(body, max_body_chars)
    ticket_section = f"{header}\n\n{trimmed_body}".strip() if trimmed_body else header

    expected = parse_expected_files(body)
    repo_files = list_repo_files(repo_root)
    matching_tests = find_matching_tests(expected, repo_files)

    target_files: list[str] = []
    for rel in [*expected, *matching_tests]:
        if rel not in target_files:
            target_files.append(rel)

    outline_lines: list[str] = []
    for rel in target_files:
        safe = _safe_rel_path(repo_root, rel)
        if safe is None:
            continue
        if safe.is_file() and not safe.is_symlink():
            spans = extract_outline(safe)
            outline_lines.append(
                _format_file_entry(rel, spans, max_symbols=None) if spans else f"{rel}: (no symbols)"
            )
        else:
            outline_lines.append(f"{rel}: (new file)")

    outlines_section = "## Outlines\n" + ("\n".join(outline_lines) if outline_lines else "(none)")

    # Ensure cached repo map exists and fill remaining budget cleanly.
    full_map, _hit = load_or_build_map(repo_root, budget=1500)

    bundle = ticket_section
    if len(bundle) + 2 + len(outlines_section) <= max_chars:
        bundle = f"{bundle}\n\n{outlines_section}"
    else:
        avail = max_chars - len(bundle) - 2
        if avail > len("## Outlines\n"):
            bundle = f"{bundle}\n\n{_truncate_to_chars(outlines_section, avail)}"

    map_prefix = "\n\n## Repo map\n"
    remaining = max_chars - len(bundle) - len(map_prefix)
    if remaining > 20 and full_map:
        map_lines: list[str] = []
        used = 0
        for line in full_map.splitlines():
            sep = 1 if map_lines else 0
            if used + sep + len(line) > remaining:
                break
            map_lines.append(line)
            used += sep + len(line)
        if map_lines:
            bundle = f"{bundle}{map_prefix}" + "\n".join(map_lines)

    return _truncate_to_chars(bundle, max_chars)


# --- CLI ---


def _cmd_outline(args: argparse.Namespace) -> int:
    target = Path(args.file)
    if not target.is_file():
        print(f"repomap: file not found: {target}", file=sys.stderr)
        return 1
    spans = extract_outline(target)
    if args.as_json:
        print(json.dumps([{"symbol": s.symbol, "start": s.start, "end": s.end} for s in spans], indent=2))
        return 0
    for span in spans:
        print(span.format())
    return 0


def _cmd_map(args: argparse.Namespace) -> int:
    repo_root = resolve_repo_root(Path(args.repo) if args.repo else None)
    text, _hit = load_or_build_map(repo_root, budget=args.budget, use_cache=not args.no_cache)
    if text:
        print(text)
    return 0


def _cmd_pack(args: argparse.Namespace) -> int:
    repo_root = resolve_repo_root(Path(args.repo) if args.repo else None)
    issue_data: dict[str, Any] | None = None
    if args.issue_json:
        issue_data = _parse_gh_json(Path(args.issue_json).read_text(encoding="utf-8"))
    try:
        bundle = pack_ticket(args.ticket, repo_root, budget=args.budget, issue_data=issue_data)
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"repomap: {exc}", file=sys.stderr)
        return 1
    print(bundle)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="repomap",
        description="Deterministic AST/regex repo map, symbol outline, and ticket context packer",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    po = sub.add_parser("outline", help="Extract symbol:start-end outline for a file")
    po.add_argument("file", help="Path to source or Markdown file")
    po.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    po.set_defaults(fn=_cmd_outline)

    pm = sub.add_parser("map", help="Generate or load cached repository symbol map")
    pm.add_argument("--budget", type=int, default=1500, help="Token budget (~4 chars/token)")
    pm.add_argument("--repo", help="Repository path (default: git root of cwd)")
    pm.add_argument("--no-cache", action="store_true", help="Ignore existing cache and rebuild")
    pm.set_defaults(fn=_cmd_map)

    pp = sub.add_parser("pack", help="Pack ticket body, cached repo map, and expected/test outlines")
    pp.add_argument("ticket", help="Issue number (e.g. 34 or #34)")
    pp.add_argument("--budget", type=int, default=2400, help="Total token budget (<2500)")
    pp.add_argument("--repo", help="Repository path (default: git root of cwd)")
    pp.add_argument("--issue-json", help="Optional path to pre-fetched issue JSON")
    pp.set_defaults(fn=_cmd_pack)

    args = parser.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
