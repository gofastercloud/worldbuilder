#!/usr/bin/env python3
"""Transparent CLI output compressor with ``rtk`` auto-detection and stdlib fallback.

Wraps arbitrary shell commands (``trim.py -- <cmd...>``), delegating supported tools
to ``rtk`` when available on ``PATH`` and otherwise applying stdlib-only compression:
stripping ANSI escape codes/spinners, collapsing passing ``pytest`` output to one
line while keeping full failure names and concise tracebacks, trimming ``git status``
and ``git diff`` boilerplate, and capping output to 4,000 characters with head+tail
preservation while never altering exit codes or dropping error lines on failure.

Stdlib only (Python 3.9+).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

MAX_CHARS = 4000
RTK_COMMANDS = frozenset({"pytest", "git", "gh", "ruff", "cargo", "npm"})

# ANSI/VT escape sequences: OSC, CSI, and 2-byte / charset ESC sequences.
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ESC_RE = re.compile(r"\x1b(?:[@-Z\\-_]|[()#][A-Za-z0-9])")
_BRAILLE_SPINNER_RE = re.compile(r"^[\u2800-\u28ff]+\s*")

_PYTEST_SUMMARY_RE = re.compile(
    r"^=+\s*(.+?\b(?:passed|failed|error|errors|skipped|xfailed|xpassed|"
    r"deselected|no tests ran)\b.*?)\s*=+\s*$",
    re.MULTILINE,
)
_PYTEST_PASS_SUMMARY_RE = re.compile(
    r"^=+\s*(.+?\b(?:passed|skipped|xfailed|xpassed|deselected)\b.*?)\s*=+\s*$"
)
_PYTEST_BOILERPLATE_RE = re.compile(
    r"^(?:=+\s*test session starts\s*=+|"
    r"platform\s+.+?--\s*Python\s+|"
    r"(?:rootdir|configfile|testpaths|plugins|cachedir):\s|"
    r"collecting\s+\.\.\.|"
    r"collected\s+\d+\s+items?|"
    r"--\s*Docs:\s*https://docs\.pytest\.org)\b"
)
_PYTEST_DOTS_PASS_RE = re.compile(r"^\S+\s+[.sxX]+\s+\[\s*\d+%\]\s*$")
_PYTEST_VERBOSE_PASS_RE = re.compile(r"^.+::.+\s+(?:PASSED|SKIPPED|XFAIL|XPASS)\b(?:\s+\[\s*\d+%\])?\s*$")
_PYTEST_SECTION_RE = re.compile(r"^=+\s*(FAILURES|ERRORS|short test summary info)\s*=+\s*$")
_PYTEST_FAILURE_HEAD_RE = re.compile(r"^_+\s+.+?\s+_+$")
_PYTEST_TB_IMPORTANT_RE = re.compile(r"^(?:>\s+|E\s+|\S+:\d+:\s+\S+)")

_GIT_STATUS_HINT_LINE_RE = re.compile(r'^\s*\(use "git .*\)\s*$')
_GIT_STATUS_INLINE_HINT_RE = re.compile(r'\s*\(use "git [^)]+\)')
_GIT_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)\s*$")
_GIT_DIFF_INDEX_RE = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+(?: \d+)?\s*$")

_ERROR_LINE_RE = re.compile(
    r"(?:"
    r"^\s*(?:FAIL|FAILED|ERROR|FATAL|CRITICAL|PANIC)\b|"
    r"^\s*E\s+\S|"
    r"^\s*>\s+\S|"
    r"^\s*Traceback \(most recent call last\):|"
    r"^\s*-->\s+\S+:\d+(?::\d+)?|"
    r"^\s*[●×✕✖]\s+\S|"  # noqa: RUF001
    r"^\s*not ok\s+\d+|"
    r"^\s*npm\s+(?:ERR!|error)\b|"
    r"\b(?:error|fatal|failed):|"
    r"\berror\[[A-Za-z0-9_-]+\]:|"
    r"\b[A-Za-z0-9_]*(?:Error|Exception):|"
    r"^\S+:\d+(?::\d+)?:\s+(?:error|fatal|FAILED|[A-Za-z0-9_]*(?:Error|Exception)|(?-i:[A-Z]{1,6}\d{3,4}))\b|"
    r"^\s*(?-i:[A-Z]{1,6}\d{3,4})\s+\S|"
    r"^\s*Found\s+[1-9]\d*\s+(?:errors?|diagnostics?)\b|"
    r"^\s*Tests:\s+.*\b[1-9]\d*\s+failed\b|"
    r"^\s*[1-9]\d*\s+errors?,\s+\d+\s+warnings?"
    r")",
    re.IGNORECASE,
)


def find_rtk() -> str | None:
    """Return the path to ``rtk`` on ``PATH`` if installed, else ``None``."""
    return shutil.which("rtk")


def supports_rtk(cmd: Sequence[str]) -> bool:
    """Return ``True`` when ``cmd`` invokes a tool supported by ``rtk``."""
    if not cmd:
        return False
    return Path(cmd[0]).name in RTK_COMMANDS


def _apply_backspaces(line: str) -> str:
    if "\x08" not in line:
        return line
    chars: list[str] = []
    for ch in line:
        if ch == "\x08":
            if chars:
                chars.pop()
        else:
            chars.append(ch)
    return "".join(chars)


def strip_ansi_and_spinners(text: str) -> str:
    """Strip ANSI escape sequences, carriage-return spinner frames, and backspaces."""
    if not text:
        return text
    had_trailing_nl = text.endswith("\n")
    cleaned = _OSC_RE.sub("", text)
    cleaned = _CSI_RE.sub("", cleaned)
    cleaned = _ESC_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n")

    out_lines: list[str] = []
    for raw_line in cleaned.split("\n"):
        line = raw_line.split("\r")[-1] if "\r" in raw_line else raw_line
        line = _apply_backspaces(line)
        line = _BRAILLE_SPINNER_RE.sub("", line)
        out_lines.append(line)

    result = "\n".join(out_lines)
    if had_trailing_nl and result and not result.endswith("\n"):
        result += "\n"
    return result


def _collapse_blank_lines(lines: Sequence[str]) -> list[str]:
    collapsed: list[str] = []
    prev_blank = True
    for line in lines:
        is_blank = not line.strip()
        if is_blank and prev_blank:
            continue
        collapsed.append(line)
        prev_blank = is_blank
    while collapsed and not collapsed[-1].strip():
        collapsed.pop()
    return collapsed


def _is_error_line(line: str) -> bool:
    return bool(_ERROR_LINE_RE.search(line))


def _trim_traceback_block(block: list[str], max_lines: int = 25) -> list[str]:
    if len(block) <= max_lines:
        return block
    keep_indices = set(range(4)) | set(range(len(block) - 4, len(block)))
    for idx, line in enumerate(block):
        if _PYTEST_TB_IMPORTANT_RE.match(line) or _is_error_line(line):
            keep_indices.add(idx)

    trimmed: list[str] = []
    last_kept = -1
    for idx in sorted(keep_indices):
        if last_kept != -1 and idx > last_kept + 1:
            trimmed.append(f"... [{idx - last_kept - 1} traceback lines trimmed] ...")
        trimmed.append(block[idx])
        last_kept = idx
    return trimmed


def compress_pytest(text: str, returncode: int) -> str:
    """Collapse passing pytest output to 1 line; keep failure names and concise tracebacks."""
    if returncode == 0:
        for line in reversed(text.splitlines()):
            match = _PYTEST_PASS_SUMMARY_RE.match(line.strip())
            if match:
                return f"{match.group(1).strip()}\n"
        return text

    lines = text.splitlines()
    kept: list[str] = []
    in_traceback_section = False
    current_tb: list[str] = []

    def flush_tb() -> None:
        if current_tb:
            kept.extend(_trim_traceback_block(current_tb))
            current_tb.clear()

    for line in lines:
        stripped = line.strip()
        sec_match = _PYTEST_SECTION_RE.match(stripped)
        if sec_match:
            flush_tb()
            in_traceback_section = sec_match.group(1) in ("FAILURES", "ERRORS")
            kept.append(line)
            continue

        if in_traceback_section:
            if _PYTEST_FAILURE_HEAD_RE.match(stripped):
                flush_tb()
                kept.append(line)
            elif stripped.startswith("=") and _PYTEST_SUMMARY_RE.match(stripped):
                flush_tb()
                in_traceback_section = False
                kept.append(line)
            else:
                current_tb.append(line)
            continue

        if _PYTEST_BOILERPLATE_RE.match(stripped):
            continue
        if _PYTEST_DOTS_PASS_RE.match(stripped) or _PYTEST_VERBOSE_PASS_RE.match(stripped):
            continue
        kept.append(line)

    flush_tb()
    collapsed = _collapse_blank_lines(kept)
    return ("\n".join(collapsed) + "\n") if collapsed else ""


def compress_git_status(text: str) -> str:
    """Strip ``(use "git ...")`` hint boilerplate from ``git status`` output."""
    kept: list[str] = []
    for line in text.splitlines():
        if _GIT_STATUS_HINT_LINE_RE.match(line):
            continue
        kept.append(_GIT_STATUS_INLINE_HINT_RE.sub("", line))
    collapsed = _collapse_blank_lines(kept)
    return ("\n".join(collapsed) + "\n") if collapsed else ""


def compress_git_diff(text: str) -> str:
    """Strip ``index <sha>..<sha>`` and redundant ``---``/``+++`` headers from ``git diff``."""
    lines = text.splitlines()
    kept: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if _GIT_DIFF_INDEX_RE.match(line):
            i += 1
            continue
        header_match = _GIT_DIFF_HEADER_RE.match(line)
        if header_match:
            kept.append(line)
            path_a, path_b = header_match.group(1), header_match.group(2)
            i += 1
            # Consume optional metadata lines (mode/index) before --- / +++ headers.
            while i < len(lines) and (
                _GIT_DIFF_INDEX_RE.match(lines[i])
                or lines[i].startswith(("old mode ", "new mode ", "new file mode ", "deleted file mode "))
            ):
                if not _GIT_DIFF_INDEX_RE.match(lines[i]):
                    kept.append(lines[i])
                i += 1
            if i + 1 < len(lines) and lines[i] == f"--- a/{path_a}" and lines[i + 1] == f"+++ b/{path_b}":
                i += 2
            continue
        kept.append(line)
        i += 1
    collapsed = _collapse_blank_lines(kept)
    return ("\n".join(collapsed) + "\n") if collapsed else ""


def _slice_head_tail(text: str, max_chars: int) -> tuple[str, str, int]:
    """Return ``(head, tail, omitted_count)`` fitting a truncation marker inside ``max_chars``."""
    sample_marker = "\n... [truncated 999999 chars] ...\n"
    if max_chars <= len(sample_marker) + 2:
        half = max(0, max_chars // 2)
        return text[:half], "", len(text) - half

    avail = max_chars - len(sample_marker)
    head_budget = avail // 2
    tail_budget = avail - head_budget

    head = text[:head_budget]
    nl_head = head.rfind("\n")
    if nl_head > head_budget // 2:
        head = head[: nl_head + 1]

    tail = text[-tail_budget:] if tail_budget > 0 else ""
    nl_tail = tail.find("\n")
    if nl_tail != -1 and nl_tail < len(tail) // 2:
        tail = tail[nl_tail + 1 :]

    omitted = len(text) - len(head) - len(tail)
    return head, tail, omitted


def _render_kept_lines(lines: Sequence[str], keep: set[int]) -> str:
    """Render kept line indices with truncation markers across omitted gaps."""
    parts: list[str] = []
    idx = 0
    total = len(lines)
    while idx < total:
        if idx in keep:
            parts.append(lines[idx])
            idx += 1
            continue
        gap_chars = 0
        while idx < total and idx not in keep:
            gap_chars += len(lines[idx])
            idx += 1
        marker = f"... [truncated {gap_chars} chars] ...\n"
        if parts and not parts[-1].endswith("\n"):
            marker = "\n" + marker
        parts.append(marker)
    return "".join(parts)


def _truncate_preserving_errors(text: str, max_chars: int) -> str | None:
    """Return error-preserving truncated text, or ``None`` if no error lines exist."""
    lines = text.splitlines(keepends=True)
    if len(lines) <= 1:
        return text if _is_error_line(text) else None

    error_indices = {i for i, line in enumerate(lines) if _is_error_line(line)}
    if not error_indices:
        return None

    keep = set(error_indices)
    rendered = _render_kept_lines(lines, keep)
    if len(rendered) >= max_chars:
        error_only = "".join(lines[i] for i in sorted(error_indices))
        if len(error_only) <= max_chars:
            return error_only
        return truncate_head_tail(error_only, max_chars=max_chars, preserve_errors=False)

    budget_left = max_chars - len(rendered)
    head_idx = 0
    tail_idx = len(lines) - 1
    added_non_error: list[int] = []

    while head_idx <= tail_idx and budget_left > 0:
        progressed = False
        while head_idx <= tail_idx and head_idx in keep:
            head_idx += 1
        if head_idx <= tail_idx and len(lines[head_idx]) <= budget_left:
            keep.add(head_idx)
            added_non_error.append(head_idx)
            budget_left -= len(lines[head_idx])
            head_idx += 1
            progressed = True
        elif head_idx <= tail_idx:
            head_idx = tail_idx + 1

        while tail_idx >= head_idx and tail_idx in keep:
            tail_idx -= 1
        if tail_idx >= head_idx and len(lines[tail_idx]) <= budget_left:
            keep.add(tail_idx)
            added_non_error.append(tail_idx)
            budget_left -= len(lines[tail_idx])
            tail_idx -= 1
            progressed = True
        elif tail_idx >= head_idx:
            tail_idx = head_idx - 1

        if not progressed:
            break

    rendered = _render_kept_lines(lines, keep)
    while len(rendered) > max_chars and added_non_error:
        keep.remove(added_non_error.pop())
        rendered = _render_kept_lines(lines, keep)
    return rendered


def truncate_head_tail(text: str, max_chars: int = MAX_CHARS, *, preserve_errors: bool = False) -> str:
    """Cap ``text`` to ``max_chars`` preserving head and tail (and error lines when requested)."""
    if max_chars <= 0:
        if preserve_errors:
            errs = [line for line in text.splitlines() if _is_error_line(line)]
            return ("\n".join(errs) + "\n") if errs else ""
        return ""
    if len(text) <= max_chars:
        return text

    if preserve_errors:
        preserved = _truncate_preserving_errors(text, max_chars)
        if preserved is not None:
            return preserved

    head, tail, omitted = _slice_head_tail(text, max_chars)
    marker = f"\n... [truncated {omitted} chars] ...\n"
    if len(head) + len(marker) + len(tail) > max_chars:
        over = len(head) + len(marker) + len(tail) - max_chars
        if len(head) >= over:
            head = head[: len(head) - over]
        else:
            tail = tail[over - len(head) :]
            head = ""
        omitted = len(text) - len(head) - len(tail)
        marker = f"\n... [truncated {omitted} chars] ...\n"
    return f"{head}{marker}{tail}"


def _is_pytest_cmd(cmd: Sequence[str]) -> bool:
    if not cmd:
        return False
    name = Path(cmd[0]).name
    if name == "pytest" or name.startswith("pytest-"):
        return True
    return "pytest" in cmd[1:4]


def _git_subcommand(cmd: Sequence[str]) -> str | None:
    if not cmd or Path(cmd[0]).name not in ("git", "agent-git"):
        return None
    skip_next = False
    for arg in cmd[1:]:
        if skip_next:
            skip_next = False
            continue
        if arg in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"):
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        return arg
    return None


def compress_output(text: str, cmd: Sequence[str], returncode: int, max_chars: int = MAX_CHARS) -> str:
    """Apply ANSI stripping, tool-specific compression, and head+tail truncation."""
    cleaned = strip_ansi_and_spinners(text)
    if _is_pytest_cmd(cmd) or (
        "test session starts" in cleaned and _PYTEST_SUMMARY_RE.search(cleaned) is not None
    ):
        cleaned = compress_pytest(cleaned, returncode)
    else:
        git_sub = _git_subcommand(cmd)
        if git_sub == "status":
            cleaned = compress_git_status(cleaned)
        elif git_sub in ("diff", "show"):
            cleaned = compress_git_diff(cleaned)

    return truncate_head_tail(cleaned, max_chars=max_chars, preserve_errors=(returncode != 0))


def _balance_streams(
    stdout_text: str, stderr_text: str, cmd: Sequence[str], returncode: int, max_chars: int
) -> tuple[str, str]:
    preserve = returncode != 0
    out_clean = compress_output(stdout_text, cmd, returncode, max_chars=max_chars)
    err_raw = strip_ansi_and_spinners(stderr_text)
    err_clean = truncate_head_tail(err_raw, max_chars=max_chars, preserve_errors=preserve)

    if len(out_clean) + len(err_clean) <= max_chars:
        return out_clean, err_clean

    if preserve and err_clean:
        err_budget = min(len(err_clean), max(max_chars // 2, max_chars - len(out_clean)))
        err_final = truncate_head_tail(err_raw, max_chars=err_budget, preserve_errors=True)
        out_budget = max(0, max_chars - len(err_final))
        out_final = compress_output(stdout_text, cmd, returncode, max_chars=out_budget)
        return out_final, err_final

    if err_clean:
        err_budget = min(len(err_clean), max(max_chars // 3, max_chars - len(out_clean)))
        err_final = truncate_head_tail(err_raw, max_chars=err_budget, preserve_errors=preserve)
        out_budget = max(0, max_chars - len(err_final))
        out_final = compress_output(stdout_text, cmd, returncode, max_chars=out_budget)
        return out_final, err_final

    return out_clean, ""


def parse_args(argv: Sequence[str]) -> tuple[list[str], int]:
    """Parse ``trim.py [--max-chars N] [--] <cmd...>`` arguments."""
    args = list(argv)
    max_chars = MAX_CHARS
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--":
            return args[idx + 1 :], max_chars
        if token in ("-h", "--help"):
            print("usage: trim.py [--max-chars N] -- <cmd...>", file=sys.stderr)
            raise SystemExit(0)
        if token == "--max-chars":
            if idx + 1 >= len(args):
                raise ValueError("--max-chars requires an integer argument")
            max_chars = int(args[idx + 1])
            idx += 2
            continue
        if token.startswith("--max-chars="):
            max_chars = int(token.split("=", 1)[1])
            idx += 1
            continue
        return args[idx:], max_chars
    return [], max_chars


def _resolve_agency_root(cwd: Path) -> Path:
    """Resolve the repository root that owns ``.agency/`` via ``git --git-common-dir``."""
    try:
        resolved = cwd.resolve()
    except OSError:
        return cwd
    if not resolved.is_dir():
        return cwd
    try:
        proc = subprocess.Popen(
            ["git", "-C", str(resolved), "rev-parse", "--git-common-dir"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        out, _ = proc.communicate(timeout=2)
    except (OSError, subprocess.SubprocessError):
        return cwd
    if proc.returncode != 0:
        return cwd
    raw = out.strip()
    if not raw:
        return cwd
    common = Path(raw)
    if not common.is_absolute():
        common = resolved / common
    try:
        common_resolved = common.resolve()
    except OSError:
        return cwd
    if common_resolved.name == ".git" and common_resolved.parent.is_dir():
        return common_resolved.parent
    return cwd


def _log_trim_saved(
    cmd: Sequence[str],
    *,
    raw_chars: int,
    trimmed_chars: int,
    saved_chars: int,
    cwd: Path | None = None,
) -> None:
    """Best-effort append of a ``trim_saved`` event to ``.agency/events.jsonl``."""
    if saved_chars <= 0:
        return
    try:
        root = _resolve_agency_root(cwd if cwd is not None else Path.cwd())
        agency = root / ".agency"
        if agency.is_symlink():
            return
        agency.mkdir(mode=0o700, exist_ok=True)
        if agency.resolve().parent != root.resolve():
            return
        if agency.stat().st_mode & 0o077:
            os.chmod(agency, 0o700)
        events_path = agency / "events.jsonl"
        if events_path.is_symlink():
            return
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": "trim_saved",
            "raw_chars": raw_chars,
            "trimmed_chars": trimmed_chars,
            "saved_chars": saved_chars,
            "cmd": " ".join(cmd[:4])[:120],
        }
        line = json.dumps(record, separators=(",", ":")) + "\n"
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(events_path, flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        return


def run_trimmed(cmd: Sequence[str], max_chars: int = MAX_CHARS) -> int:
    """Execute ``cmd`` (via ``rtk`` when available and supported, else stdlib compression)."""
    rtk_bin = find_rtk()
    if rtk_bin is not None and supports_rtk(cmd):
        rtk_cmd = [rtk_bin, Path(cmd[0]).name, *cmd[1:]]
        try:
            proc = subprocess.run(rtk_cmd, capture_output=True, text=True, errors="replace", check=False)
        except OSError:
            pass
        else:
            if proc.stdout:
                sys.stdout.write(proc.stdout)
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            return proc.returncode

    try:
        proc = subprocess.run(list(cmd), capture_output=True, text=True, errors="replace", check=False)
    except FileNotFoundError:
        sys.stderr.write(f"trim.py: command not found: {cmd[0]}\n")
        return 127
    except OSError as exc:
        sys.stderr.write(f"trim.py: failed to execute {cmd[0]}: {exc}\n")
        return 126

    raw_out = proc.stdout or ""
    raw_err = proc.stderr or ""
    out_text, err_text = _balance_streams(raw_out, raw_err, cmd, proc.returncode, max_chars)
    raw_chars = len(raw_out) + len(raw_err)
    trimmed_chars = len(out_text) + len(err_text)
    saved_chars = raw_chars - trimmed_chars
    if saved_chars > 0:
        _log_trim_saved(cmd, raw_chars=raw_chars, trimmed_chars=trimmed_chars, saved_chars=saved_chars)
    if out_text:
        sys.stdout.write(out_text)
    if err_text:
        sys.stderr.write(err_text)
    return proc.returncode


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``trim.py``."""
    raw_argv = sys.argv[1:] if argv is None else argv
    try:
        cmd, max_chars = parse_args(raw_argv)
    except ValueError as exc:
        sys.stderr.write(f"trim.py: {exc}\n")
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if not cmd:
        sys.stderr.write("usage: trim.py [--max-chars N] -- <cmd...>\n")
        return 2

    return run_trimmed(cmd, max_chars=max_chars)


if __name__ == "__main__":
    raise SystemExit(main())
