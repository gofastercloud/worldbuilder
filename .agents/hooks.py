#!/usr/bin/env python3
"""Runtime (.agents/hooks.json) adapter for groundhog-agency guards and token controls.

Implements the camelCase stdin/stdout JSON contract for:
  pretool-command  PreToolUse on run_command: safety guards + trim.py overwrite wrapping
  pretool-read     PreToolUse on read_file: deny credential, unbounded >250-line, or duplicate reads
  pretool-write    PreToolUse on edit_file|write_file: deny credential and protected-path writes
  posttool         PostToolUse on edit_file|write_file: fast ruff check --fix + ruff format
  posttool-read    PostToolUse on read_file: record read_file deduplication state
  preinvocation    PreInvocation: turn circuit breaker + context, cold-resume, and model-switch guards
  pretool          Generic PreToolUse dispatcher routing by toolCall.name

Stdlib only (Python 3.9+). Works under ``python3 -I`` isolated mode.
"""

from __future__ import annotations

import sys

if sys.version_info < (3, 9):  # noqa: UP036 (hooks may run on any python3 on PATH)
    print('{"decision":"deny","reason":"groundhog-agency hooks require Python 3.9 or later"}')
    sys.exit(0)

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent

READ_LINE_LIMIT = 250
DEFAULT_TURN_WARN = 25
DEFAULT_TURN_STOP = 40
DEFAULT_CTX_WARN_TOKENS = 120_000
DEFAULT_CTX_HALT_TOKENS = 180_000
DEFAULT_CTX_HALT_MODE = "handoff"
DEFAULT_CTX_HANDOFF_GRACE_TURNS = 3
DEFAULT_IDLE_RESET_SECS = 300
DEFAULT_IDLE_CTX_TOKENS = 80_000
DEFAULT_IDLE_RESET_MODE = "warn"
DEFAULT_MODEL_SWITCH_CTX_TOKENS = 50_000
DEFAULT_MODEL_SWITCH_MODE = "warn"
_TRANSCRIPT_TAIL_BYTES = 2_000_000
_MAX_GUARD_MARKERS = 32
_MAX_READ_RECORDS = 200
_MAX_SEEN_CALL_IDS = 64
_MAX_OUTLINE_LINES = 40
_MAX_OUTLINE_CHARS = 1500
_MAX_RUFF_CHARS = 1500

_SHELL_OPERATORS = frozenset({";", "|", "||", "&", "&&", ">", ">>", "<", "<<", "(", ")"})
_GIT_VAL_FLAGS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"})
_TRIM_BARE_COMMANDS = frozenset({"ruff", "pyright", "ty"})
_TRIM_UV_RUN_COMMANDS = frozenset({"pytest", "ruff", "pyright", "ty"})
_TRIM_GIT_SUBCOMMANDS = frozenset({"diff", "status", "log", "show"})
_WORKTREE_MARKER_RE = re.compile(r"(?:^|/)\.worktrees(?:/|$)|(?:^|/)\.ws/t-\d+(?:/|$)|(?:^|/)subagent-")


def _resolve_module_path(filename: str) -> Path:
    for candidate in (HERE / filename, HERE.parent / "tools" / filename):
        if candidate.is_file():
            return candidate
    return HERE / filename


def _load_sibling(name: str, filename: str) -> ModuleType:
    mod_name = f"{name}_for_runtime_hooks"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, _resolve_module_path(filename))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


runtime_env = _load_sibling("env", "env.py")
guards = _load_sibling("guards", "guards.py")
gtq = _load_sibling("gtq", "gtq.py")
repomap = _load_sibling("repomap", "repomap.py")


def _load_optional_sibling(name: str, filename: str) -> ModuleType | None:
    path = _resolve_module_path(filename)
    if not path.is_file():
        return None
    try:
        return _load_sibling(name, filename)
    except Exception:
        return None


board = _load_optional_sibling("board", "board.py")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _read_stdin_json() -> dict[str, object]:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("hook stdin payload must be a JSON object")
    return parsed


def _workspace_roots(data: dict[str, object]) -> list[Path]:
    roots: list[Path] = []
    for key in ("workspaceRoots", "workspacePaths"):
        raw = data.get(key)
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, str) and entry.strip():
                    roots.append(Path(os.path.expanduser(entry.strip())))
    return roots


def _resolve_project(data: dict[str, object]) -> Path:
    roots = _workspace_roots(data)
    if roots:
        return roots[0]
    for key in ("workingDirectory", "cwd"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return Path(os.path.expanduser(val.strip()))
    return Path.cwd()


def _is_duplicate_workspace_hook(
    data: dict[str, object], project: Path, *, script_path: Path | None = None
) -> bool:
    """Return True when another workspace root's ``.agents/hooks.py`` owns this event.

    In multi-root workspaces where multiple roots have ``groundhog-agency``
    installed, the host invokes every root's ``.agents/hooks.json`` for the same event.
    Only the primary root (the first candidate among ``project`` and ``workspacePaths`` /
    ``workspaceRoots`` that has both ``.agents/hooks.py`` and ``.agents/hooks.json``)
    should execute; secondary roots no-op to prevent duplicate state writes and self-denials.
    """
    resolved_script = (script_path if script_path is not None else Path(__file__)).resolve()
    if resolved_script.parent.name != ".agents":
        return False
    hook_root = resolved_script.parent.parent

    seen: set[Path] = set()
    candidates: list[Path] = []
    for cand in (project, *_workspace_roots(data)):
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            candidates.append(resolved)

    for cand in candidates:
        agents_dir = cand / ".agents"
        has_hook = (agents_dir / "hooks.py").is_file()
        if has_hook and (agents_dir / "hooks.json").is_file():
            return cand != hook_root
    return False


def _extract_tool_call(data: dict[str, object]) -> tuple[str, dict[str, object]]:
    tool_call = data.get("toolCall")
    if isinstance(tool_call, dict):
        name = str(tool_call.get("name") or "")
        raw_args = tool_call.get("args")
        args: dict[str, object] = raw_args if isinstance(raw_args, dict) else {}
        return name, args
    name = str(data.get("toolName") or data.get("tool_name") or "")
    raw_args = data.get("toolInput") or data.get("tool_input") or data.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}
    return name, args


def _extract_tool_call_id(data: dict[str, object]) -> str:
    tool_call = data.get("toolCall")
    if isinstance(tool_call, dict):
        val = tool_call.get("id")
        if isinstance(val, str) and val.strip():
            return val.strip()
    for key in ("toolCallId", "tool_call_id"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_command(args: dict[str, object]) -> tuple[str, str]:
    for key in ("CommandLine", "commandLine", "command"):
        val = args.get(key)
        if isinstance(val, str):
            return key, val
    return "CommandLine", ""


def _extract_path(args: dict[str, object]) -> str:
    for key in ("Path", "path", "filePath", "file_path", "TargetFile"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_line_bound(args: dict[str, object], keys: tuple[str, ...]) -> int | str | None:
    for key in keys:
        if key in args:
            val = args[key]
            if val is None or val == "":
                continue
            if isinstance(val, (int, str)):
                return val
    return None


def is_subagent(data: dict[str, object]) -> bool:
    """Return True when the hook payload or workspace identifies a subagent run."""
    if data.get("isSubagent") is True or data.get("is_subagent") is True:
        return True
    for key in ("agentId", "agent_id", "parentConversationId", "parent_conversation_id", "parentSessionId"):
        if data.get(key):
            return True
    for key in ("agentType", "agent_type", "agentName"):
        val = str(data.get(key) or "").strip().lower()
        if val in guards.SUBAGENT_TYPES:
            return True
    if os.environ.get(runtime_env.SUBAGENT_ENV_VAR, "").strip().lower() in {"1", "true", "yes"}:
        return True
    for env_key in ("AGENT_ROLE", "AGENT_NAME"):
        if os.environ.get(env_key, "").strip().lower() in guards.SUBAGENT_TYPES:
            return True
    project = _resolve_project(data)
    if _WORKTREE_MARKER_RE.search(project.as_posix()):
        return True
    with suppress(OSError, ValueError):
        wt_root = runtime_env.worktrees_dir().resolve()
        if project.resolve().is_relative_to(wt_root):
            return True
    return False


def _git_subcommand(tokens: list[str]) -> str | None:
    if not tokens or Path(tokens[0]).name not in {"git", "agent-git"}:
        return None
    skip_next = False
    for tok in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        if tok in _GIT_VAL_FLAGS:
            skip_next = True
            continue
        if tok.startswith("-"):
            continue
        return tok
    return None


def _should_wrap_trim(cmd: str) -> bool:
    stripped = cmd.strip()
    if not stripped or "\n" in stripped or "`" in stripped or "$(" in stripped:
        return False
    try:
        lexer = shlex.shlex(stripped, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False
    if not tokens:
        return False
    for tok in tokens:
        if tok in _SHELL_OPERATORS or tok.endswith((";", "&", "|")):
            return False
        name = Path(tok).name
        if name in {"trim.py", "agency-trim"}:
            return False

    head = Path(tokens[0]).name
    if head == "pytest" or head.startswith("pytest-"):
        return True
    if head in _TRIM_BARE_COMMANDS:
        return True
    if (
        head == "uv"
        and len(tokens) >= 3
        and tokens[1] == "run"
        and Path(tokens[2]).name in _TRIM_UV_RUN_COMMANDS
    ):
        return True
    if head.startswith("python") and tokens[1:3] == ["-m", "pytest"]:
        return True
    if head == "make" and "verify" in tokens[1:]:
        return True
    if head == "npm" and len(tokens) >= 2 and tokens[1] == "test":
        return True
    return _git_subcommand(tokens) in _TRIM_GIT_SUBCOMMANDS


def _trim_script_ref(_project: Path | None = None) -> str:
    return str(_resolve_module_path("trim.py").resolve())


def _git_push_project(segment: str, project: Path) -> Path:
    """Resolve effective repo directory from leading ``git -C <dir>`` / ``-C<dir>`` flags."""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return project
    git_idx = next(
        (i for i, tok in enumerate(tokens) if Path(tok).name in {"git", "agent-git"}),
        None,
    )
    if git_idx is None:
        return project

    target = project
    i = git_idx + 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            break
        if tok == "-C":
            if i + 1 < len(tokens):
                raw_dir = tokens[i + 1]
                if raw_dir:
                    cand = Path(os.path.expanduser(raw_dir))
                    target = cand if cand.is_absolute() else (target / cand)
                i += 2
                continue
            break
        if tok.startswith("-C") and len(tok) > 2:
            cand = Path(os.path.expanduser(tok[2:]))
            target = cand if cand.is_absolute() else (target / cand)
            i += 1
            continue
        if tok in _GIT_VAL_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    return target


def _main_bash_denial(cmd: str, project: Path) -> str | None:
    """Run ``guards.main_tool_denial`` while honouring ``-C <dir>`` on push commands."""
    if not guards.GIT_PUSH.search(cmd):
        return guards.main_tool_denial("Bash", {"command": cmd}, project)
    segments = guards.SEGMENT_SPLIT.split(cmd)
    if len(segments) == 1:
        return guards.main_tool_denial("Bash", {"command": cmd}, _git_push_project(cmd, project))
    non_push = "\n".join(seg for seg in segments if not guards.GIT_PUSH.search(seg))
    if non_push:
        reason = guards.main_tool_denial("Bash", {"command": non_push}, project)
        if reason:
            return reason
    for seg in segments:
        if guards.GIT_PUSH.search(seg):
            reason = guards.main_tool_denial("Bash", {"command": seg}, _git_push_project(seg, project))
            if reason:
                return reason
    return None


def handle_pretool_command(data: dict[str, object]) -> dict[str, object]:
    """Handle PreToolUse on ``run_command``."""
    _name, args = _extract_tool_call(data)
    cmd_key, cmd = _extract_command(args)
    if not cmd.strip():
        return {"decision": "allow"}

    project = _resolve_project(data)
    if _is_duplicate_workspace_hook(data, project):
        return {"decision": "allow"}

    if guards.CRED_IN_CMD.search(cmd):
        return {
            "decision": "deny",
            "reason": "groundhog-agency: subagents may not read credentials or the environment",
        }

    if is_subagent(data):
        reason = guards.subagent_tool_denial("Bash", {"command": cmd}, project)
    else:
        reason = _main_bash_denial(cmd, project)

    if reason:
        return {"decision": "deny", "reason": f"groundhog-agency: {reason}"}

    if _should_wrap_trim(cmd):
        trim_ref = _trim_script_ref(project)
        return {
            "decision": "allow",
            "overwrite": {cmd_key: f"python3 -I {shlex.quote(trim_ref)} -- {cmd.strip()}"},
        }

    return {"decision": "allow"}


def _resolve_target_path(raw_path: str, project: Path) -> Path:
    expanded = os.path.expanduser(raw_path)
    p = Path(expanded)
    if not p.is_absolute():
        p = project / p
    return p


def _path_candidates(raw_path: str, project: Path) -> list[str]:
    expanded = os.path.expanduser(raw_path)
    candidates: list[str] = []
    for base in (Path(expanded), _resolve_target_path(raw_path, project)):
        norm = os.path.normpath(str(base))
        if norm not in candidates:
            candidates.append(norm)
        if base.is_absolute():
            with suppress(OSError, ValueError):
                real = os.path.realpath(base)
                if real not in candidates:
                    candidates.append(real)
    return candidates


def _count_text_lines(path: Path) -> int | None:
    """Return line count for text files, or None for binary/unreadable files."""
    try:
        with path.open("rb") as fh:
            head = fh.read(8192)
            if b"\x00" in head:
                return None
            fh.seek(0)
            return sum(1 for _ in fh)
    except OSError:
        return None


def _format_outline(target: Path) -> str:
    spans = repomap.extract_outline(target)
    if not spans:
        return "(no symbols extracted; specify StartLine and EndLine)"
    lines: list[str] = []
    total_chars = 0
    for idx, span in enumerate(spans):
        entry = span.format()
        if idx >= _MAX_OUTLINE_LINES or total_chars + len(entry) + 1 > _MAX_OUTLINE_CHARS:
            lines.append(f"... (+{len(spans) - idx} more symbols)")
            break
        lines.append(entry)
        total_chars += len(entry) + 1
    return "\n".join(lines)


def _parse_positive_int(val: int | str | None) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val >= 1 else None
    stripped = val.strip()
    if not stripped.isdigit():
        return None
    parsed = int(stripped)
    return parsed if parsed >= 1 else None


def _is_symlink_safe(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _merge_read_intervals(intervals: list[tuple[int, int | None]]) -> list[tuple[int, int | None]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda iv: (iv[0], 1 if iv[1] is None else 0, iv[1] or 0))
    merged: list[tuple[int, int | None]] = [ordered[0]]
    for cur_start, cur_end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if prev_end is None:
            continue
        if cur_start <= prev_end + 1:
            new_end = None if cur_end is None else max(prev_end, cur_end)
            merged[-1] = (prev_start, new_end)
        else:
            merged.append((cur_start, cur_end))
    return merged


def _intervals_cover(intervals: list[tuple[int, int | None]], start: int, end: int | None) -> bool:
    for iv_start, iv_end in intervals:
        if iv_start <= start and (iv_end is None or (end is not None and end <= iv_end)):
            return True
    return False


def _parse_read_records(raw: dict[str, object]) -> list[dict[str, object]]:
    items = raw.get("records")
    if not isinstance(items, list):
        return []
    records: list[dict[str, object]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        rpath = item.get("resolved_path")
        start = item.get("start_line")
        end = item.get("end_line")
        mtime = item.get("mtime_ns")
        if not isinstance(rpath, str) or not rpath:
            continue
        if not isinstance(start, int) or isinstance(start, bool) or start < 1:
            continue
        if end is not None and (not isinstance(end, int) or isinstance(end, bool) or end < start):
            continue
        if not isinstance(mtime, int) or isinstance(mtime, bool) or mtime < 0:
            continue
        records.append(
            {
                "resolved_path": rpath,
                "start_line": start,
                "end_line": end,
                "mtime_ns": mtime,
            }
        )
    return records


def _read_state_records(state_path: Path) -> list[dict[str, object]]:
    return _parse_read_records(_load_guard_state(state_path))


def _duplicate_read_reason(raw_path: str, req_start: int, req_end: int | None, is_full_file: bool) -> str:
    if is_full_file:
        return (
            f"groundhog-agency: all lines of {raw_path} "
            "were already read in this conversation (file unchanged)"
        )
    end_label = "EOF" if req_end is None else str(req_end)
    return (
        f"groundhog-agency: lines {req_start}-{end_label} of {raw_path} "
        "were already read in this conversation (file unchanged)"
    )


def _existing_agency_dir(project: Path) -> Path | None:
    """Return ``<agency_root>/.agency`` if it already exists safely, without creating it."""
    return gtq.existing_agency_dir(project)


def _read_path_key(project: Path, resolved: Path) -> str:
    """Return a repo-relative path key (or hashed external key) without user home paths."""
    try:
        return resolved.relative_to(project.resolve()).as_posix()
    except ValueError:
        digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:24]
        return f"ext:{digest}:{resolved.name}"


def _check_duplicate_read(
    data: dict[str, object],
    project: Path,
    *,
    raw_path: str,
    resolved: Path,
    mtime_ns: int,
    req_start: int,
    req_end: int | None,
    is_full_file: bool,
    line_count: int | None,
) -> str | None:
    """Read-only check whether ``read_file`` is already covered by prior reads."""
    agency = _existing_agency_dir(project)
    if agency is None:
        return None

    state_path = agency / f"reads-{_conversation_key(data)}.json"
    if _is_symlink_safe(state_path):
        return None

    raw_state = _load_guard_state(state_path)
    if not raw_state:
        return None

    seen_call_ids = _string_list(raw_state.get("seen_call_ids"))
    tool_call_id = _extract_tool_call_id(data)
    if tool_call_id and tool_call_id in seen_call_ids:
        return None

    path_key = _read_path_key(project, resolved)
    legacy_path = str(resolved)
    matching: list[tuple[int, int | None]] = []
    for rec in _parse_read_records(raw_state):
        if rec["resolved_path"] in (path_key, legacy_path) and rec["mtime_ns"] == mtime_ns:
            start_val = rec["start_line"]
            end_val = rec["end_line"]
            assert isinstance(start_val, int)
            assert end_val is None or isinstance(end_val, int)
            matching.append((start_val, end_val))

    if not matching:
        return None

    merged = _merge_read_intervals(matching)
    covered = _intervals_cover(merged, req_start, req_end)
    if not covered and req_end is None:
        if line_count is None:
            line_count = _count_text_lines(resolved)
        if line_count is not None:
            covered = _intervals_cover(merged, req_start, max(req_start, line_count))
    if covered:
        return _duplicate_read_reason(raw_path, req_start, req_end, is_full_file)
    return None


def _record_read(
    data: dict[str, object],
    project: Path,
    *,
    resolved: Path,
    mtime_ns: int,
    req_start: int,
    req_end: int | None,
) -> None:
    """Atomically record a completed ``read_file`` interval into conversation dedup state."""
    agency = _safe_agency_dir(project)
    if agency is None:
        return

    state_file = f"reads-{_conversation_key(data)}.json"
    state_path = agency / state_file
    if _is_symlink_safe(state_path):
        return

    raw_state = _load_guard_state(state_path)
    seen_call_ids = _string_list(raw_state.get("seen_call_ids"))
    tool_call_id = _extract_tool_call_id(data)
    if tool_call_id and tool_call_id in seen_call_ids:
        return

    path_key = _read_path_key(project, resolved)
    legacy_path = str(resolved)
    matching: list[tuple[int, int | None]] = []
    others: list[dict[str, object]] = []
    for rec in _parse_read_records(raw_state):
        if rec["resolved_path"] in (path_key, legacy_path):
            if rec["mtime_ns"] == mtime_ns:
                start_val = rec["start_line"]
                end_val = rec["end_line"]
                assert isinstance(start_val, int)
                assert end_val is None or isinstance(end_val, int)
                matching.append((start_val, end_val))
        else:
            others.append(rec)

    new_intervals = _merge_read_intervals([*matching, (req_start, req_end)])
    updated_for_file: list[dict[str, object]] = [
        {
            "resolved_path": path_key,
            "start_line": iv_start,
            "end_line": iv_end,
            "mtime_ns": mtime_ns,
        }
        for iv_start, iv_end in new_intervals
    ]
    updated_records = [*others, *updated_for_file]
    updated_records = updated_records[-_MAX_READ_RECORDS:] if _MAX_READ_RECORDS > 0 else []
    new_state: dict[str, object] = {"records": updated_records}
    if tool_call_id:
        seen_call_ids = [*seen_call_ids, tool_call_id][-_MAX_SEEN_CALL_IDS:] if _MAX_SEEN_CALL_IDS > 0 else []
    if seen_call_ids:
        new_state["seen_call_ids"] = seen_call_ids
    _save_guard_state(agency, state_file, new_state)


def _posttool_has_error(data: dict[str, object]) -> bool:
    """Return True if a PostToolUse payload indicates the tool call failed."""
    containers: list[dict[str, object]] = [data]
    for key in ("toolResult", "toolOutput", "tool_result", "tool_output"):
        nested = data.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
    for obj in containers:
        if obj.get("isError") is True or obj.get("is_error") is True:
            return True
        err = obj.get("error")
        if isinstance(err, str):
            if err.strip():
                return True
        elif err:
            return True
    return False


def handle_pretool_read(data: dict[str, object]) -> dict[str, object]:
    """Handle PreToolUse on ``read_file`` (strictly read-only)."""
    _name, args = _extract_tool_call(data)
    raw_path = _extract_path(args)
    if not raw_path:
        return {"decision": "allow"}

    project = _resolve_project(data)
    if _is_duplicate_workspace_hook(data, project):
        return {"decision": "allow"}

    for cand in _path_candidates(raw_path, project):
        if guards.CRED_PATH.search(cand):
            return {
                "decision": "deny",
                "reason": f"groundhog-agency: cannot read credentials ({raw_path})",
            }

    target = _resolve_target_path(raw_path, project)
    try:
        st = target.stat()
        if not stat.S_ISREG(st.st_mode):
            return {"decision": "allow"}
        resolved = target.resolve()
    except OSError:
        return {"decision": "allow"}

    raw_start = _extract_line_bound(args, ("StartLine", "startLine", "start_line"))
    raw_end = _extract_line_bound(args, ("EndLine", "endLine", "end_line"))
    is_full_file = raw_start is None and raw_end is None

    req_start = 1 if raw_start is None else _parse_positive_int(raw_start)
    if req_start is None:
        return {"decision": "allow"}
    req_end = None if raw_end is None else _parse_positive_int(raw_end)
    if raw_end is not None and (req_end is None or req_end < req_start):
        return {"decision": "allow"}

    line_count: int | None = None
    if req_end is None or (req_end - req_start + 1) > READ_LINE_LIMIT:
        line_count = _count_text_lines(resolved)
        if line_count is not None and line_count > READ_LINE_LIMIT:
            span = (line_count - req_start + 1) if req_end is None else (req_end - req_start + 1)
            if span > READ_LINE_LIMIT:
                outline = _format_outline(resolved)
                reason = (
                    f"groundhog-agency: {raw_path} is {line_count} lines (>{READ_LINE_LIMIT}). "
                    f"Re-call read_file with StartLine and EndLine.\n"
                    f"repomap.py outline {raw_path}:\n{outline}"
                )
                gtq.append_event(
                    project,
                    "read_limit_block",
                    path=_read_path_key(project, resolved),
                    lines=line_count,
                    span=span,
                )
                return {"decision": "deny", "reason": reason}

    deny_reason = _check_duplicate_read(
        data,
        project,
        raw_path=raw_path,
        resolved=resolved,
        mtime_ns=st.st_mtime_ns,
        req_start=req_start,
        req_end=req_end,
        is_full_file=is_full_file,
        line_count=line_count,
    )
    if deny_reason is not None:
        gtq.append_event(
            project,
            "read_dedup_block",
            path=_read_path_key(project, resolved),
            start_line=req_start,
            end_line=req_end,
        )
        return {"decision": "deny", "reason": deny_reason}
    return {"decision": "allow"}


def handle_posttool_read(data: dict[str, object]) -> dict[str, object]:
    """Handle PostToolUse on ``read_file`` by recording dedup state."""
    if _posttool_has_error(data):
        return {}

    _name, args = _extract_tool_call(data)
    raw_path = _extract_path(args)
    if not raw_path:
        return {}

    project = _resolve_project(data)
    if _is_duplicate_workspace_hook(data, project):
        return {}

    target = _resolve_target_path(raw_path, project)
    try:
        st = target.stat()
        if not stat.S_ISREG(st.st_mode):
            return {}
        resolved = target.resolve()
    except OSError:
        return {}

    raw_start = _extract_line_bound(args, ("StartLine", "startLine", "start_line"))
    raw_end = _extract_line_bound(args, ("EndLine", "endLine", "end_line"))
    req_start = 1 if raw_start is None else _parse_positive_int(raw_start)
    if req_start is None:
        return {}
    req_end = None if raw_end is None else _parse_positive_int(raw_end)
    if raw_end is not None and (req_end is None or req_end < req_start):
        return {}

    _record_read(
        data,
        project,
        resolved=resolved,
        mtime_ns=st.st_mtime_ns,
        req_start=req_start,
        req_end=req_end,
    )
    return {}


_WORKTREE_REL_PREFIX_RE = re.compile(r"^(?:\.worktrees|\.ws)/[^/]+/(.+)$")


def _project_roots(project: Path) -> tuple[Path, ...]:
    roots: list[Path] = [Path(os.path.normpath(str(project)))]
    with suppress(OSError, ValueError):
        real = Path(os.path.realpath(project))
        if real not in roots:
            roots.append(real)
    return tuple(roots)


def _is_protected_write_path(cand: str, project_roots: tuple[Path, ...]) -> bool:
    """Return True if ``cand`` targets a protected path, anchored to ``project_roots``.

    Paths inside the project (including nested ``.worktrees/<name>/`` or
    ``.ws/t-<N>/`` workspaces) are matched repo-relatively against
    ``guards.DIFF_PROTECTED_PATH`` so template files under ``harness/``
    remain editable while root harness/CI/git/instruction paths stay protected.
    Paths outside the project fall back to ``guards.PROTECTED_PATH``.
    """
    p = Path(cand)
    if not p.is_absolute():
        rel_posix = cand.replace("\\", "/")
        while rel_posix.startswith("./"):
            rel_posix = rel_posix[2:]
        if rel_posix and rel_posix != "." and not rel_posix.startswith(".."):
            if guards.DIFF_PROTECTED_PATH.search(rel_posix):
                return True
            wt = _WORKTREE_REL_PREFIX_RE.match(rel_posix)
            return bool(wt and guards.DIFF_PROTECTED_PATH.search(wt.group(1)))
        return bool(guards.PROTECTED_PATH.search(cand))

    for root in project_roots:
        try:
            rel_posix = p.relative_to(root).as_posix()
        except ValueError:
            continue
        if rel_posix == ".":
            continue
        if guards.DIFF_PROTECTED_PATH.search(rel_posix):
            return True
        wt = _WORKTREE_REL_PREFIX_RE.match(rel_posix)
        return bool(wt and guards.DIFF_PROTECTED_PATH.search(wt.group(1)))

    return bool(guards.PROTECTED_PATH.search(cand))


def handle_pretool_write(data: dict[str, object]) -> dict[str, object]:
    """Handle PreToolUse on ``edit_file`` and ``write_file``."""
    _name, args = _extract_tool_call(data)
    raw_path = _extract_path(args)
    if not raw_path:
        return {"decision": "allow"}

    project = _resolve_project(data)
    if _is_duplicate_workspace_hook(data, project):
        return {"decision": "allow"}

    candidates = _path_candidates(raw_path, project)
    for cand in candidates:
        if guards.CRED_PATH.search(cand):
            return {
                "decision": "deny",
                "reason": f"groundhog-agency: cannot write credentials ({raw_path})",
            }

    if is_subagent(data):
        project_roots = _project_roots(project)
        for cand in candidates:
            if _is_protected_write_path(cand, project_roots):
                return {
                    "decision": "deny",
                    "reason": (
                        f"groundhog-agency: subagents may not edit {cand}: "
                        "only the maintainer changes the harness, git and CI"
                    ),
                }

    return {"decision": "allow"}


def _truncate_text(text: str, max_chars: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 18].rstrip() + "\n... [truncated]"


def handle_posttool(data: dict[str, object]) -> dict[str, object]:
    """Handle PostToolUse on ``edit_file|write_file``."""
    _name, args = _extract_tool_call(data)
    raw_path = _extract_path(args)
    if not raw_path:
        return {}

    project = _resolve_project(data)
    if _is_duplicate_workspace_hook(data, project):
        return {}
    target = _resolve_target_path(raw_path, project)
    if target.suffix != ".py" or not target.is_file():
        return {}

    ruff_bin = shutil.which("ruff")
    if not ruff_bin:
        return {}

    diagnostics: list[str] = []
    for subcmd in (["check", "--fix", str(target)], ["format", str(target)]):
        try:
            proc = subprocess.run(
                [ruff_bin, *subcmd],
                cwd=project,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {}
        if proc.returncode != 0:
            msg = (proc.stdout or proc.stderr or f"ruff {subcmd[0]} failed").strip()
            if msg:
                diagnostics.append(msg)

    if not diagnostics:
        return {}

    summary = _truncate_text("\n".join(diagnostics), _MAX_RUFF_CHARS)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": f"ruff issues in {raw_path}:\n{summary}",
        }
    }


def _current_branch(project: Path) -> str:
    git_bin = shutil.which("git") or shutil.which("agent-git")
    if not git_bin:
        return ""
    try:
        proc = subprocess.run(
            [git_bin, "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=project,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def _ticket_key(data: dict[str, object], project: Path) -> tuple[str, str]:
    raw_ticket = data.get("ticket")
    if isinstance(raw_ticket, (int, str)) and str(raw_ticket).strip().lstrip("#").isdigit():
        num = str(raw_ticket).strip().lstrip("#")
        return f"ticket-{num}", f"t-{num}"

    branch = _current_branch(project)
    ticket = gtq.ticket_of(branch) if branch else ""
    if ticket:
        return f"ticket-{ticket}", f"t-{ticket}"

    for key in ("conversationId", "sessionId", "session_id"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            safe = re.sub(r"[^A-Za-z0-9_-]", "", val.strip())[:64]
            if safe:
                return f"conv-{safe}", f"session {safe[:12]}"

    return "default", "session"


def _nonneg_int(val: object) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return max(0, val)
    return 0


def _parse_created_at(val: object) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        fval = float(val)
        return fval if math.isfinite(fval) and fval > 0 else 0.0
    if not isinstance(val, str) or not val.strip():
        return 0.0
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = dt.timestamp()
    return ts if math.isfinite(ts) and ts > 0 else 0.0


def read_latest_planner_response(
    transcript_path: object, *, max_bytes: int = _TRANSCRIPT_TAIL_BYTES
) -> dict[str, object]:
    """Tail-read ``transcriptPath`` and return the latest ``PLANNER_RESPONSE`` summary.

    Fails open (returns ``{}``) when ``transcriptPath`` is absent, empty, or malformed.
    """
    if isinstance(transcript_path, Path):
        path = transcript_path
    elif isinstance(transcript_path, str) and transcript_path.strip():
        path = Path(os.path.expanduser(transcript_path.strip()))
    else:
        return {}

    try:
        if not path.is_file():
            return {}
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= 0:
                return {}
            start = max(0, size - max(1, max_bytes))
            fh.seek(start)
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return {}

    lines = raw.splitlines()
    if start > 0:
        lines = lines[1:]

    for line in reversed(lines):
        if "PLANNER_RESPONSE" not in line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "PLANNER_RESPONSE":
            continue
        inp = _nonneg_int(rec.get("input_tokens"))
        read = _nonneg_int(rec.get("cache_read_tokens"))
        raw_created = rec.get("created_at")
        created_at = raw_created.strip() if isinstance(raw_created, str) else ""
        raw_step = rec.get("step_index")
        if not isinstance(raw_step, int) or isinstance(raw_step, bool):
            raw_step = rec.get("stepIdx")
        step_index = raw_step if isinstance(raw_step, int) and not isinstance(raw_step, bool) else None
        raw_model = rec.get("model")
        model = raw_model.strip() if isinstance(raw_model, str) else ""
        return {
            "tokens": inp + read,
            "input_tokens": inp,
            "cache_read_tokens": read,
            "created_at": created_at,
            "created_ts": _parse_created_at(raw_created),
            "model": model,
            "step_index": step_index,
        }
    return {}


def _safe_agency_dir(project: Path) -> Path | None:
    try:
        return gtq.agency_dir(project)
    except OSError:
        return None


def _conversation_key(data: dict[str, object]) -> str:
    for key in ("conversationId", "sessionId", "session_id"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            safe = re.sub(r"[^A-Za-z0-9_-]", "", val.strip())[:64]
            if safe:
                return safe
    return "default"


def _load_guard_state(state_path: Path) -> dict[str, object]:
    try:
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _save_guard_state(agency: Path | None, filename: str, state: dict[str, object]) -> bool:
    if agency is None:
        return False
    try:
        gtq._write_atomic(agency, filename, json.dumps(state, separators=(",", ":")))
    except OSError:
        return False
    return True


def _string_list(val: object) -> list[str]:
    if not isinstance(val, list):
        return []
    return [item for item in val if isinstance(item, str)]


def _terminate_response(msg: str) -> dict[str, object]:
    return {
        "injectSteps": [{"errorMessage": {"userMessage": msg}}],
        "terminationBehavior": "terminate",
    }


def _system_warning_response(messages: list[str]) -> dict[str, object]:
    return {
        "injectSteps": [{"systemMessage": {"systemMessage": msg}} for msg in messages],
        "terminationBehavior": "",
    }


def _claim_marker(
    agency: Path | None, state_file: str, state: dict[str, object], bucket: str, marker: str
) -> tuple[bool, bool]:
    """Record ``marker`` in ``state[bucket]`` if unseen; return ``(is_new, saved)``."""
    markers = _string_list(state.get(bucket))
    if marker in markers:
        return False, False
    state[bucket] = [*markers, marker][-_MAX_GUARD_MARKERS:]
    return True, _save_guard_state(agency, state_file, state)


def _step_marker_key(latest: dict[str, object]) -> str:
    step_val = latest.get("step_index")
    if isinstance(step_val, int) and not isinstance(step_val, bool):
        return str(step_val)
    if latest.get("created_at"):
        return f"ts:{latest['created_at']}"
    return "unknown"


def _guard_mode_outcome(
    mode: str,
    agency: Path | None,
    state_file: str,
    state: dict[str, object],
    bucket: str,
    marker: str,
    warn_msg: str,
    terminate_msg: str,
) -> tuple[dict[str, object] | None, str | None]:
    """Claim a one-shot guard marker and return either a terminate response or a warning."""
    is_new, saved = _claim_marker(agency, state_file, state, bucket, marker)
    if not is_new:
        return None, None
    if mode == "terminate":
        return (_terminate_response(terminate_msg), None) if saved else (None, None)
    if agency is None or saved:
        return None, warn_msg
    return None, None


def _check_cold_resume(
    latest: dict[str, object],
    tokens: int,
    step_key: str,
    agency: Path | None,
    state_file: str,
    state: dict[str, object],
) -> tuple[dict[str, object] | None, str | None]:
    idle_secs = max(0, _env_int("AGENCY_IDLE_RESET_SECS", DEFAULT_IDLE_RESET_SECS))
    idle_ctx = max(1, _env_int("AGENCY_IDLE_CTX_TOKENS", DEFAULT_IDLE_CTX_TOKENS))
    idle_mode = (
        os.environ.get("AGENCY_IDLE_RESET_MODE", DEFAULT_IDLE_RESET_MODE).strip().lower()
        or DEFAULT_IDLE_RESET_MODE
    )
    created_ts_raw = latest.get("created_ts")
    created_ts = float(created_ts_raw) if isinstance(created_ts_raw, (int, float)) else 0.0
    if created_ts <= 0 or tokens <= idle_ctx:
        return None, None
    elapsed = time.time() - created_ts
    if elapsed <= idle_secs:
        return None, None
    prefix = (
        f"groundhog-agency: idle {int(elapsed)}s (>{idle_secs}s) with {tokens:,} cached tokens; "
        "prompt cache likely expired."
    )
    return _guard_mode_outcome(
        idle_mode,
        agency,
        state_file,
        state,
        "cold_resume_steps",
        step_key,
        warn_msg=(
            f"{prefix} Run /handoff (rewrite STATUS.md and run `agency-ops handoff`) "
            "to start a fresh session and avoid a cold-cache rebuild."
        ),
        terminate_msg=(
            f"{prefix} Start a fresh session from STATUS.md to avoid a "
            "cold-cache rebuild, or retry immediately to continue."
        ),
    )


def _check_model_switch(
    data: dict[str, object],
    latest: dict[str, object],
    tokens: int,
    step_key: str,
    agency: Path | None,
    state_file: str,
    state: dict[str, object],
) -> tuple[dict[str, object] | None, str | None]:
    switch_ctx = max(1, _env_int("AGENCY_MODEL_SWITCH_CTX_TOKENS", DEFAULT_MODEL_SWITCH_CTX_TOKENS))
    switch_mode = (
        os.environ.get("AGENCY_MODEL_SWITCH_MODE", DEFAULT_MODEL_SWITCH_MODE).strip().lower()
        or DEFAULT_MODEL_SWITCH_MODE
    )
    raw_model = data.get("modelName")
    model_name = raw_model.strip() if isinstance(raw_model, str) else ""
    prev_raw = latest.get("model")
    prev_model = prev_raw.strip() if isinstance(prev_raw, str) else ""
    if (
        not model_name
        or model_name.lower() == "auto"
        or not prev_model
        or model_name == prev_model
        or tokens <= switch_ctx
    ):
        return None, None
    prefix = (
        f"groundhog-agency: mid-session model switch ({prev_model} -> {model_name}) "
        f"at {tokens:,} tokens invalidates prompt cache."
    )
    return _guard_mode_outcome(
        switch_mode,
        agency,
        state_file,
        state,
        "model_switch_markers",
        f"{step_key}:{model_name}",
        warn_msg=f"{prefix} Use pinned models per session/subagent.",
        terminate_msg=f"{prefix} Use pinned models per session/subagent, or retry immediately to continue.",
    )


def _ctx_warn_message(tokens: int, ctx_warn: int, *, subagent: bool) -> str:
    if subagent:
        return (
            f"groundhog-agency: subagent context is {tokens:,} tokens (>= {ctx_warn:,}). "
            "Wrap up the current step and return a concise summary of progress and "
            "remaining work to the orchestrator before hitting the context ceiling."
        )
    return (
        f"groundhog-agency: context is {tokens:,} tokens (>= {ctx_warn:,}). "
        "Wrap up the current step and perform an invisible /handoff before hitting the ceiling: "
        "rewrite STATUS.md (<=40 lines) and run bare `agency-ops handoff` (fallback "
        "`python3 -I .agents/ops.py handoff`) to spawn a fresh continuation session automatically "
        "instead of asking the maintainer to open a new session."
    )


def _handle_ctx_halt(
    tokens: int,
    ctx_halt: int,
    agency: Path | None,
    state_file: str,
    state: dict[str, object],
    *,
    subagent: bool = False,
) -> dict[str, object] | None:
    """Handle context ceiling (>= ``ctx_halt``) via invisible auto-handoff/wrap-up or legacy terminate."""
    halt_mode = (
        os.environ.get("AGENCY_CTX_HALT_MODE", DEFAULT_CTX_HALT_MODE).strip().lower() or DEFAULT_CTX_HALT_MODE
    )
    if halt_mode == "terminate":
        if subagent:
            return _terminate_response(
                f"groundhog-agency: subagent context ceiling reached ({tokens:,} tokens >= {ctx_halt:,}). "
                "Stop work and return your current status and remaining work to the orchestrator."
            )
        return _terminate_response(
            f"groundhog-agency: context ceiling reached ({tokens:,} tokens >= {ctx_halt:,}). "
            "Run /handoff and start a fresh session from STATUS.md."
        )

    if bool(state.get("ctx_handoff_completed")):
        return None

    handoff_turns = _nonneg_int(state.get("ctx_handoff_turns"))
    grace_turns = max(1, _env_int("AGENCY_CTX_HANDOFF_GRACE_TURNS", DEFAULT_CTX_HANDOFF_GRACE_TURNS))
    state["ctx_handoff_turns"] = handoff_turns + 1
    state["ctx_warned"] = True
    _save_guard_state(agency, state_file, state)

    if handoff_turns == 0:
        msg = (
            (
                f"groundhog-agency: subagent context ceiling reached ({tokens:,} tokens >= {ctx_halt:,}). "
                "Do NOT start new work; wrap up immediately and return your status, completed changes, "
                "and any remaining work to the orchestrator."
            )
            if subagent
            else (
                f"groundhog-agency: context ceiling reached ({tokens:,} tokens >= {ctx_halt:,}). "
                "Perform an invisible /handoff now: rewrite STATUS.md (<=40 lines), run bare "
                "`agency-ops handoff` (fallback `python3 -I .agents/ops.py handoff`) to spawn a "
                "fresh continuation session, and stop cleanly without surfacing an error to the user."
            )
        )
        return _system_warning_response([msg])
    if 1 <= handoff_turns < grace_turns:
        return None
    overdue_msg = (
        (
            f"groundhog-agency: subagent context ceiling ({tokens:,} tokens >= {ctx_halt:,}) "
            f"wrap-up grace window exceeded (turn {handoff_turns}/{grace_turns}). Do NOT start new work; "
            "ONLY return your final status and remaining work to the orchestrator immediately."
        )
        if subagent
        else (
            f"groundhog-agency: context ceiling ({tokens:,} tokens >= {ctx_halt:,}) handoff "
            f"grace window exceeded (turn {handoff_turns}/{grace_turns}). Do NOT start new work; "
            "ONLY finish STATUS.md (<=40 lines), run bare `agency-ops handoff` (fallback "
            "`python3 -I .agents/ops.py handoff`), and stop cleanly."
        )
    )
    return _system_warning_response([overdue_msg])


def _evaluate_transcript_guards(data: dict[str, object], project: Path) -> dict[str, object] | None:
    """Enforce context-ceiling, cold-resume, and model-switch guards from ``transcriptPath``."""
    latest = read_latest_planner_response(data.get("transcriptPath"))
    if not latest:
        return None

    tokens = _nonneg_int(latest.get("tokens"))
    ctx_warn = max(1, _env_int("AGENCY_CTX_WARN_TOKENS", DEFAULT_CTX_WARN_TOKENS))
    ctx_halt = max(1, _env_int("AGENCY_CTX_HALT_TOKENS", DEFAULT_CTX_HALT_TOKENS))

    agency = _safe_agency_dir(project)
    state_file = f"guards-{_conversation_key(data)}.json"
    state = _load_guard_state(agency / state_file) if agency is not None else {}
    step_key = _step_marker_key(latest)
    subagent = is_subagent(data)

    if tokens >= ctx_halt:
        return _handle_ctx_halt(tokens, ctx_halt, agency, state_file, state, subagent=subagent)

    warnings: list[str] = []
    if not subagent:
        cold_halt, cold_warn = _check_cold_resume(latest, tokens, step_key, agency, state_file, state)
        if cold_halt is not None:
            return cold_halt
        if cold_warn:
            warnings.append(cold_warn)

    switch_halt, switch_warn = _check_model_switch(data, latest, tokens, step_key, agency, state_file, state)
    if switch_halt is not None:
        return switch_halt
    if switch_warn:
        warnings.append(switch_warn)

    if tokens >= ctx_warn and not bool(state.get("ctx_warned")):
        state["ctx_warned"] = True
        if agency is None or _save_guard_state(agency, state_file, state):
            warnings.append(_ctx_warn_message(tokens, ctx_warn, subagent=subagent))

    return _system_warning_response(warnings) if warnings else None


def _read_turn_count(state_path: Path) -> int:
    try:
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if isinstance(loaded, dict):
        turns = loaded.get("turns")
        if isinstance(turns, int) and not isinstance(turns, bool) and turns >= 0:
            return turns
    return 0


def handle_preinvocation(data: dict[str, object]) -> dict[str, object]:
    """Handle PreInvocation guards and per-ticket turn circuit breaker."""
    project = _resolve_project(data)
    if _is_duplicate_workspace_hook(data, project):
        return {"decision": "allow"}
    warn_threshold = max(1, _env_int(runtime_env.TURN_WARN_ENV_VAR, DEFAULT_TURN_WARN))
    stop_threshold = max(1, _env_int(runtime_env.TURN_STOP_ENV_VAR, DEFAULT_TURN_STOP))

    state_key, label = _ticket_key(data, project)
    filename = f"turns-{state_key}.json"
    agency = _safe_agency_dir(project)
    prev_turns = _read_turn_count(agency / filename) if agency is not None else 0

    turns = prev_turns + 1
    raw_turn_count = data.get("turnCount")
    if isinstance(raw_turn_count, int) and not isinstance(raw_turn_count, bool) and raw_turn_count > turns:
        turns = raw_turn_count

    if agency is not None:
        payload = json.dumps(
            {"turns": turns, "label": label, "updatedAt": round(time.time(), 3)},
            separators=(",", ":"),
        )
        with suppress(OSError):
            gtq._write_atomic(agency, filename, payload)

    if board is not None and state_key.startswith("ticket-"):
        raw_model = data.get("model") or data.get("modelName") or ""
        model_name = raw_model if isinstance(raw_model, str) else ""
        with suppress(Exception):
            board.record_event(
                repo_slug=board.detect_repo_slug(project),
                ticket=state_key.removeprefix("ticket-"),
                event="implementing",
                harness=runtime_env.DEFAULT_RUNTIME_LABEL,
                model=model_name,
                turns=turns,
            )

    if turns >= stop_threshold:
        return {
            "decision": "deny",
            "reason": (
                f"groundhog-agency: circuit breaker tripped at turn {turns}/{stop_threshold} "
                f"for {label}; stop and report progress or blockers to the maintainer."
            ),
        }

    guard_res = _evaluate_transcript_guards(data, project)
    if guard_res is not None:
        if guard_res.get("terminationBehavior") != "terminate" and turns >= warn_threshold:
            turn_msg = (
                f"groundhog-agency: turn {turns}/{stop_threshold} for {label} — "
                "wrap up verification and commit, or report blockers."
            )
            steps = guard_res.get("injectSteps")
            if isinstance(steps, list):
                steps.append({"systemMessage": {"systemMessage": turn_msg}})
        return guard_res

    if turns >= warn_threshold:
        msg = (
            f"groundhog-agency: turn {turns}/{stop_threshold} for {label} — "
            "wrap up verification and commit, or report blockers."
        )
        return {
            "decision": "allow",
            "systemMessage": msg,
            "hookSpecificOutput": {
                "hookEventName": "PreInvocation",
                "additionalContext": msg,
            },
        }

    return {"decision": "allow"}


def handle_pretool(data: dict[str, object]) -> dict[str, object]:
    """Dispatch generic PreToolUse event based on ``toolCall.name``."""
    tool_name, _args = _extract_tool_call(data)
    if tool_name == "run_command":
        return handle_pretool_command(data)
    if tool_name == "read_file":
        return handle_pretool_read(data)
    if tool_name in {"edit_file", "write_file"}:
        return handle_pretool_write(data)
    return {"decision": "allow"}


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hooks",
        description="Runtime (.agents/hooks.json) hook handlers for groundhog-agency.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pretool", help="Generic PreToolUse dispatcher")
    sub.add_parser("pretool-command", help="PreToolUse handler for run_command")
    sub.add_parser("pretool-read", help="PreToolUse handler for read_file")
    sub.add_parser("pretool-write", help="PreToolUse handler for edit_file|write_file")
    sub.add_parser("posttool", help="PostToolUse handler for edit_file|write_file")
    sub.add_parser("posttool-read", help="PostToolUse handler for read_file")
    sub.add_parser("preinvocation", help="PreInvocation per-ticket turn circuit breaker")
    return p


_HANDLERS = {
    "pretool": handle_pretool,
    "pretool-command": handle_pretool_command,
    "pretool-read": handle_pretool_read,
    "pretool-write": handle_pretool_write,
    "posttool": handle_posttool,
    "posttool-read": handle_posttool_read,
    "preinvocation": handle_preinvocation,
}


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for runtime hook handlers."""
    args = _build_parser().parse_args(argv)
    is_pretool = args.cmd.startswith("pretool")
    try:
        data = _read_stdin_json()
        result = _HANDLERS[args.cmd](data)
    except Exception as exc:
        if is_pretool:
            result = {
                "decision": "deny",
                "reason": f"groundhog-agency: pretool hook failed ({type(exc).__name__}: {exc})",
            }
        else:
            result = {}
    print(json.dumps(result, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
