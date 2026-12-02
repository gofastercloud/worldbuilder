#!/usr/bin/env python3
"""Zero-token deterministic pre-review gate for ticket branches.

Validates a ticket branch mechanically in a temporary worktree before spawning
a reviewer LLM session: runs the verify command (preferring ``agent-box``),
checks protected paths via ``guards.diff_problems``, checks ``Expected files``
scope, and scans for newly skipped or deleted tests.

Stdlib only (Python 3.9+). Callable as a CLI or imported as a module.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import importlib.util
import json
import re
import shlex
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent


def _load_guards() -> ModuleType:
    name = "guards_for_precheck"
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, HERE / "guards.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


guards = _load_guards()
_workspace_mod: ModuleType | None = None


def _load_workspace() -> ModuleType:
    global _workspace_mod
    if _workspace_mod is None:
        name = "workspace_for_precheck"
        existing = sys.modules.get(name)
        if existing is not None:
            _workspace_mod = existing
        else:
            spec = importlib.util.spec_from_file_location(name, HERE / "workspace.py")
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            _workspace_mod = mod
    return _workspace_mod


TICKET_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
SHELL_META_RE = re.compile(r"[;&|><`$()\n]")
HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*•]|\d+\.)\s+")
BACKTICK_RE = re.compile(r"`([^`]+)`")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

SKIP_DECORATOR_NAMES = frozenset(
    {
        "pytest.mark.skip",
        "pytest.mark.skipif",
        "pytest.mark.xfail",
        "mark.skip",
        "mark.skipif",
        "mark.xfail",
        "unittest.skip",
        "unittest.skipIf",
        "unittest.skipUnless",
        "unittest.expectedFailure",
        "skip",
        "skipif",
        "skipIf",
        "skipUnless",
        "expectedFailure",
        "xfail",
    }
)
SKIP_CALL_NAMES = frozenset(
    {
        "pytest.skip",
        "pytest.xfail",
        "self.skipTest",
        "unittest.TestCase.skipTest",
        "pytest.mark.skip",
        "pytest.mark.skipif",
        "pytest.mark.xfail",
        "mark.skip",
        "mark.skipif",
        "mark.xfail",
        "unittest.skip",
        "unittest.skipIf",
        "unittest.skipUnless",
        "unittest.expectedFailure",
    }
)
CONDITIONAL_SKIP_NAMES = frozenset(
    {
        "pytest.mark.skipif",
        "mark.skipif",
        "skipif",
        "unittest.skipIf",
        "unittest.skipUnless",
        "skipIf",
        "skipUnless",
    }
)
UNITTEST_CONDITIONAL_SKIP_NAMES = frozenset(
    {
        "unittest.skipIf",
        "unittest.skipUnless",
        "skipIf",
        "skipUnless",
    }
)
EXEC_FILE_MODES = frozenset({"100644", "100755"})
SKIP_LINE_RE = re.compile(
    r"^\+\s*(?:@(?:pytest\.mark\.(?:skip|skipif|xfail)"
    r"|unittest\.(?:skip|skipIf|skipUnless|expectedFailure))|pytest\.(?:skip|xfail)\()"
)
DELETED_TEST_RE = re.compile(r"^-\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")
ADDED_TEST_RE = re.compile(r"^\+\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")

_AGENT_BOX_INFRA_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Permission denied \(os error 13\)|EACCES", re.IGNORECASE), "uv/sandbox permission denied"),
    (
        re.compile(
            r"Cannot connect to the Docker daemon|Is the docker daemon running"
            r"|docker: command not found|colima",
            re.IGNORECASE,
        ),
        "container daemon unavailable",
    ),
    (
        re.compile(r"Unable to find image|groundhog-agent-box|OCI runtime|container runtime", re.IGNORECASE),
        "container image or runtime unavailable",
    ),
    (
        re.compile(
            r"Network connectivity is disabled"
            r"|not found in the cache|wasn't found in the cache"
            r"|because you are offline|in offline mode",
            re.IGNORECASE,
        ),
        "offline package cache miss",
    ),
    (
        re.compile(
            r"(?:^|\b(?:sh|bash|zsh|make):\s*(?:\d+:\s*)?)"
            r"(?:\S+:\s*command not found|command not found:\s*\S+)\b"
            r"|^/bin/(?:sh|bash|dash):\s*\d+:\s*\S+:\s*not found\s*$"
            r"|^(?:/usr/bin/)?env:\s*[^:\n]+:\s*No such file or directory\s*$"
            r"|^make:\s*(?:execvp:\s*)?\S+:\s*No such file or directory\s*$"
            r"|\bexec:\s*(?:\"[^\"]+\"|\S+):\s*"
            r"(?:(?:executable file\s+)?not found|stat\s+[^:\n]+:\s*no such file or directory)\b",
            re.IGNORECASE | re.MULTILINE,
        ),
        "toolchain unavailable in container",
    ),
    (re.compile(r"^agent-box:", re.MULTILINE), "agent-box launcher error"),
)


def _normalise_ticket(ticket: int | str) -> str:
    cleaned = str(ticket).strip().lstrip("#")
    if not cleaned or not TICKET_ID_RE.fullmatch(cleaned):
        raise ValueError(f"invalid ticket identifier: {ticket!r}")
    return cleaned


def _validate_ref(ref: str, label: str) -> str:
    cleaned = ref.strip()
    if not cleaned or cleaned.startswith("-") or any(c.isspace() for c in cleaned):
        raise ValueError(f"invalid {label}: {ref!r}")
    return cleaned


def _git(project: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(
        ["git", *args],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if check and res.returncode != 0:
        msg = (res.stderr.strip().splitlines() or ["git failed"])[-1]
        raise RuntimeError(msg)
    return res


def _resolve_base(project: Path, base: str | None) -> str:
    if base is not None:
        return _validate_ref(base, "base branch")
    default = guards.default_branch(project)
    remote_ref = f"refs/remotes/origin/{default}"
    if _git(project, "rev-parse", "--verify", "--quiet", remote_ref, check=False).returncode == 0:
        return f"origin/{default}"
    return default


def parse_expected_files(body: str) -> list[str]:
    """Extract declared file patterns from a ticket's ``## Expected files`` section."""
    if not body:
        return []
    cleaned_body = HTML_COMMENT_RE.sub("", body)
    lines = cleaned_body.splitlines()
    in_section = False
    out: list[str] = []
    for line in lines:
        heading = HEADING_RE.match(line)
        if heading:
            if in_section:
                break
            if heading.group(1).strip().lower() == "expected files":
                in_section = True
            continue
        if not in_section:
            continue
        stripped = LIST_PREFIX_RE.sub("", line).strip()
        if not stripped:
            continue
        tick = BACKTICK_RE.search(stripped)
        candidate = tick.group(1).strip() if tick else stripped.split()[0].strip(",;:")
        if candidate.lower() in {"none", "(none)", "n/a", "tbd", "-"}:
            continue
        normalised = candidate.removeprefix("./")
        if normalised and normalised not in out:
            out.append(normalised)
    return out


def fetch_ticket_metadata(ticket_id: str, project: Path) -> tuple[str | None, frozenset[str], str | None]:
    """Fetch a GitHub issue body and label names using ``agent-gh`` (or ``gh`` fallback)."""
    errors: list[str] = []
    for cli in ("agent-gh", "gh"):
        exe = shutil.which(cli)
        if not exe:
            continue
        try:
            res = subprocess.run(
                [exe, "issue", "view", ticket_id, "--json", "body,labels"],
                cwd=project,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{cli} failed ({exc})")
            continue
        if res.returncode == 0:
            try:
                data = json.loads(res.stdout or "{}")
            except json.JSONDecodeError:
                return res.stdout, frozenset(), None
            if not isinstance(data, dict):
                errors.append(f"{cli} returned unexpected JSON")
                continue
            body = str(data.get("body") or "")
            raw_labels = data.get("labels")
            labels: set[str] = set()
            if isinstance(raw_labels, list):
                for item in raw_labels:
                    if isinstance(item, dict) and isinstance(item.get("name"), str):
                        labels.add(item["name"].strip().lower())
                    elif isinstance(item, str):
                        labels.add(item.strip().lower())
            return body, frozenset(labels), None
        err = (res.stderr.strip().splitlines() or ["issue view failed"])[-1]
        errors.append(f"{cli} issue view failed ({err})")
    if errors:
        return None, frozenset(), "; ".join(errors)
    return None, frozenset(), "neither agent-gh nor gh found on PATH"


def fetch_ticket_body(ticket_id: str, project: Path) -> tuple[str | None, str | None]:
    """Fetch a GitHub issue body using ``agent-gh`` (or ``gh`` fallback)."""
    body, _labels, note = fetch_ticket_metadata(ticket_id, project)
    return body, note


def _apply_test_regressions(
    regressions: Sequence[str],
    *,
    allow_test_deletion: bool,
    blockers: list[str],
    notes: list[str],
) -> None:
    """Record test regressions as blockers, or downgrade deleted tests when allow-test-deletion is set."""
    for item in regressions:
        if allow_test_deletion and item.startswith("deleted test function "):
            notes.append(f"intentional test deletion allowed (allow-test-deletion): {item}")
        else:
            blockers.append(item)


_TEST_DIR_NAMES = frozenset({"tests", "test", "__tests__", "spec", "specs"})


def _is_test_path(path: str) -> bool:
    """Return True for conventional test file paths allowed during TDD."""
    parts = Path(path.removeprefix("./")).parts
    if not parts:
        return False
    if any(part.lower() in _TEST_DIR_NAMES for part in parts[:-1]):
        return True
    stem = Path(parts[-1].lower()).stem
    return stem.startswith("test_") or stem.endswith(("_test", ".test", ".spec", "_spec"))


def _matches_expected(path: str, expected: Sequence[str]) -> bool:
    norm_path = path.removeprefix("./")
    for raw in expected:
        exp = raw.removeprefix("./")
        if exp.endswith("/") and norm_path.startswith(exp):
            return True
        if any(ch in exp for ch in "*?[") and fnmatch.fnmatch(norm_path, exp):
            return True
        if norm_path == exp:
            return True
    return False


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return _dotted_name(node.func)
    return ""


def _const_bool(node: ast.AST) -> bool | None:
    """Return constant truth value for a literal/unary-not constant, or None."""
    if isinstance(node, ast.Constant):
        return bool(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        inner = _const_bool(node.operand)
        return (not inner) if inner is not None else None
    return None


def _is_constant_expr(node: ast.AST) -> bool:
    """Return True when ``node`` has a statically constant truth value."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is not None and _is_constant_expr(k)) and _is_constant_expr(v)
            for k, v in zip(node.keys, node.values)
        )
    if isinstance(node, ast.UnaryOp):
        return _is_constant_expr(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_constant_expr(node.left) and _is_constant_expr(node.right)
    if isinstance(node, ast.Compare):
        return _is_constant_expr(node.left) and all(_is_constant_expr(c) for c in node.comparators)
    if isinstance(node, ast.BoolOp):
        if all(_is_constant_expr(v) for v in node.values):
            return True
        if isinstance(node.op, ast.Or) and any(_const_bool(v) is True for v in node.values):
            return True
        return isinstance(node.op, ast.And) and any(_const_bool(v) is False for v in node.values)
    if isinstance(node, ast.IfExp):
        return (
            _is_constant_expr(node.test) and _is_constant_expr(node.body) and _is_constant_expr(node.orelse)
        )
    return False


def _has_valid_reason(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and bool(node.value.strip())
    if isinstance(node, ast.JoinedStr):
        if any(isinstance(v, ast.FormattedValue) for v in node.values):
            return True
        return any(
            isinstance(v, ast.Constant) and isinstance(v.value, str) and bool(v.value.strip())
            for v in node.values
        )
    return True


def _is_allowed_conditional_skip(node: ast.AST, name: str) -> bool:
    if not isinstance(node, ast.Call):
        return False
    reason_node: ast.AST | None = None
    cond_kw: ast.AST | None = None
    for kw in node.keywords:
        if kw.arg == "reason":
            reason_node = kw.value
        elif kw.arg == "condition":
            cond_kw = kw.value

    if name in UNITTEST_CONDITIONAL_SKIP_NAMES:
        cond_node = node.args[0] if node.args else cond_kw
        if reason_node is None and len(node.args) >= 2:
            reason_node = node.args[1]
        if cond_node is None or reason_node is None:
            return False
        return not _is_constant_expr(cond_node) and _has_valid_reason(reason_node)

    if not node.args or reason_node is None:
        return False
    if any(_is_constant_expr(arg) for arg in node.args):
        return False
    return _has_valid_reason(reason_node)


def _is_blocked_skip_node(node: ast.AST, name: str) -> bool:
    if name not in CONDITIONAL_SKIP_NAMES:
        return True
    return not _is_allowed_conditional_skip(node, name)


def _is_allowed_skip_line(line: str) -> bool:
    stripped = line[1:].lstrip()
    if not stripped.startswith("@"):
        return False
    try:
        expr = ast.parse(stripped[1:], mode="eval").body
    except SyntaxError:
        return False
    name = _dotted_name(expr)
    return name in CONDITIONAL_SKIP_NAMES and _is_allowed_conditional_skip(expr, name)


def _collect_py_stats(src: str) -> tuple[Counter[str], Counter[str]]:
    """Return (test_function_counts, skip_marker_counts) for Python source."""
    tree = ast.parse(src)
    tests: Counter[str] = Counter()
    skips: Counter[str] = Counter()

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                tests[node.name] += 1
            for dec in node.decorator_list:
                dname = _dotted_name(dec)
                if dname in SKIP_DECORATOR_NAMES and _is_blocked_skip_node(dec, dname):
                    skips[dname] += 1
        elif isinstance(node, ast.ClassDef):
            for dec in node.decorator_list:
                dname = _dotted_name(dec)
                if dname in SKIP_DECORATOR_NAMES and _is_blocked_skip_node(dec, dname):
                    skips[dname] += 1
        elif isinstance(node, ast.Call):
            cname = _dotted_name(node.func)
            if cname in SKIP_CALL_NAMES and _is_blocked_skip_node(node, cname):
                skips[cname] += 1
        elif isinstance(node, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets):
                vname = _dotted_name(node.value)
                if vname in SKIP_DECORATOR_NAMES and _is_blocked_skip_node(node.value, vname):
                    skips[vname] += 1
    return tests, skips


def _git_show(project: Path, rev: str, path: str) -> str:
    res = _git(project, "show", f"{rev}:{path}", check=False)
    return res.stdout if res.returncode == 0 else ""


def _skip_blocker_msg(path: str, marker: str | None = None) -> str:
    target = f"({marker}) in {path}" if marker else f"in {path}"
    return (
        f"introduced skipped/weakened test {target}; "
        "use a runtime capability guard inside the test (e.g. `if shutil.which(...):`) "
        "instead of `@pytest.mark.skipif` / `skip` / `xfail`"
    )


def _fallback_diff_test_scan(diff_text: str, path: str) -> list[str]:
    problems: list[str] = []
    deleted: Counter[str] = Counter()
    added: Counter[str] = Counter()
    for line in diff_text.splitlines():
        if SKIP_LINE_RE.match(line) and not _is_allowed_skip_line(line):
            problems.append(_skip_blocker_msg(path))
        m_del = DELETED_TEST_RE.match(line)
        if m_del:
            deleted[m_del.group(1)] += 1
        m_add = ADDED_TEST_RE.match(line)
        if m_add:
            added[m_add.group(1)] += 1
    for name, count in deleted.items():
        if count > added[name]:
            problems.append(f"deleted test function {name} in {path}")
    return problems


def _compare_py_test_stats(
    per_file: Sequence[tuple[str, Counter[str], Counter[str], Counter[str], Counter[str]]],
    added_globally: Counter[str],
) -> list[str]:
    problems: list[str] = []
    for path, before_tests, after_tests, before_skips, after_skips in per_file:
        for marker, after_count in after_skips.items():
            if after_count > before_skips[marker]:
                problems.append(_skip_blocker_msg(path, marker))
        for name, before_count in before_tests.items():
            removed = before_count - after_tests[name]
            if removed > 0:
                # Allow moving a test across changed files in the same branch/workspace.
                moved = min(removed, added_globally[name])
                added_globally[name] -= moved
                if removed - moved > 0:
                    problems.append(f"deleted test function {name} in {path}")
    return problems


def _extract_file_diff(unified_diff: str, path: str) -> str:
    marker = f"diff --git a/{path} b/{path}\n"
    start = unified_diff.find(marker)
    if start == -1:
        return ""
    next_chunk = unified_diff.find("\ndiff --git ", start + len(marker))
    return unified_diff[start:] if next_chunk == -1 else unified_diff[start : next_chunk + 1]


def _find_test_regressions(project: Path, base_ref: str, branch: str, changed: Sequence[str]) -> list[str]:
    py_files = [p for p in changed if p.endswith(".py") and _is_test_path(p)]
    if not py_files:
        return []

    mb_res = _git(project, "merge-base", base_ref, branch, check=False)
    merge_base = mb_res.stdout.strip() if mb_res.returncode == 0 and mb_res.stdout.strip() else base_ref

    per_file: list[tuple[str, Counter[str], Counter[str], Counter[str], Counter[str]]] = []
    added_globally: Counter[str] = Counter()
    problems: list[str] = []

    for path in py_files:
        before_src = _git_show(project, merge_base, path)
        after_src = _git_show(project, branch, path)
        try:
            before_tests, before_skips = (
                _collect_py_stats(before_src) if before_src else (Counter(), Counter())
            )
            after_tests, after_skips = _collect_py_stats(after_src) if after_src else (Counter(), Counter())
        except SyntaxError:
            diff_text = _git(
                project, "diff", "-U0", "--no-renames", f"{base_ref}...{branch}", "--", path
            ).stdout
            problems.extend(_fallback_diff_test_scan(diff_text, path))
            continue

        for name, count in after_tests.items():
            delta = count - before_tests[name]
            if delta > 0:
                added_globally[name] += delta
        per_file.append((path, before_tests, after_tests, before_skips, after_skips))

    problems.extend(_compare_py_test_stats(per_file, added_globally))
    return problems


def _find_test_regressions_ws(
    project: Path,
    base_commit: str,
    ws_dir: Path,
    changed: Sequence[str],
    unified_diff: str,
) -> list[str]:
    py_files = [p for p in changed if p.endswith(".py") and _is_test_path(p)]
    if not py_files:
        return []

    per_file: list[tuple[str, Counter[str], Counter[str], Counter[str], Counter[str]]] = []
    added_globally: Counter[str] = Counter()
    problems: list[str] = []

    for path in py_files:
        before_src = _git_show(project, base_commit, path)
        after_file = ws_dir / path
        after_src = (
            after_file.read_text(encoding="utf-8", errors="replace")
            if after_file.is_file() and not after_file.is_symlink()
            else ""
        )
        try:
            before_tests, before_skips = (
                _collect_py_stats(before_src) if before_src else (Counter(), Counter())
            )
            after_tests, after_skips = _collect_py_stats(after_src) if after_src else (Counter(), Counter())
        except SyntaxError:
            problems.extend(_fallback_diff_test_scan(_extract_file_diff(unified_diff, path), path))
            continue

        for name, count in after_tests.items():
            delta = count - before_tests[name]
            if delta > 0:
                added_globally[name] += delta
        per_file.append((path, before_tests, after_tests, before_skips, after_skips))

    problems.extend(_compare_py_test_stats(per_file, added_globally))
    return problems


def _workspace_diff_problems(ws_diff: dict[str, object]) -> list[str]:
    problems: list[str] = []
    changed_files = ws_diff.get("changed_files")
    if isinstance(changed_files, list):
        for path in changed_files:
            if isinstance(path, str) and guards.DIFF_PROTECTED_PATH.search(path):
                problems.append(guards.protected_path_problem(path))
    symlinks = ws_diff.get("symlinks")
    if isinstance(symlinks, list):
        for path in symlinks:
            if isinstance(path, str):
                problems.append(f"symlink, submodule or mode change: mode 120000 {path}")
    mode_changes = ws_diff.get("mode_changes")
    if isinstance(mode_changes, list):
        for item in mode_changes:
            if isinstance(item, dict):
                old_m = item.get("old_mode", "")
                new_m = item.get("new_mode", "")
                path = item.get("path", "")
                if isinstance(old_m, str) and isinstance(new_m, str) and {old_m, new_m} == EXEC_FILE_MODES:
                    continue
                problems.append(f"symlink, submodule or mode change: mode change {old_m} => {new_m} {path}")
    return problems


def _format_ws_diff_stat(ws_diff: dict[str, object]) -> str:
    raw_add = ws_diff.get("additions")
    raw_del = ws_diff.get("deletions")
    additions = set(raw_add) if isinstance(raw_add, list) else set()
    deletions = set(raw_del) if isinstance(raw_del, list) else set()
    changed = ws_diff.get("changed_files")
    if not isinstance(changed, list) or not changed:
        return ""
    lines: list[str] = []
    for path in changed:
        if not isinstance(path, str):
            continue
        if path in additions:
            kind = "added"
        elif path in deletions:
            kind = "deleted"
        else:
            kind = "modified"
        lines.append(f" {path} | {kind}")
    count = len(lines)
    noun = "file" if count == 1 else "files"
    lines.append(f" {count} {noun} changed")
    return "\n".join(lines)


def _is_agent_box_infra_failure(returncode: int, output: str) -> str | None:
    if returncode == 0:
        return None
    for pattern, reason in _AGENT_BOX_INFRA_PATTERNS:
        if pattern.search(output):
            return reason
    if returncode == 127:
        lowered = output.lower()
        if "not found" in lowered or "no such file or directory" in lowered:
            return "toolchain unavailable in container"
    return None


def _detect_default_verify(worktree: Path, verify: str) -> str:
    """Auto-detect ``package.json`` verify script when default ``make verify`` has no Makefile."""
    if verify.strip() != "make verify":
        return verify
    if any((worktree / name).is_file() for name in ("Makefile", "makefile", "GNUmakefile")):
        return verify
    pkg_json = worktree / "package.json"
    if not pkg_json.is_file() or pkg_json.is_symlink():
        return verify
    try:
        parsed = json.loads(pkg_json.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return verify
    scripts = parsed.get("scripts") if isinstance(parsed, dict) else None
    if not isinstance(scripts, dict):
        return verify
    if isinstance(scripts.get("ci"), str) and scripts["ci"].strip():
        return "npm run ci"
    if isinstance(scripts.get("verify"), str) and scripts["verify"].strip():
        return "npm run verify"
    if isinstance(scripts.get("test"), str) and scripts["test"].strip():
        return "npm test"
    return verify


def _build_verify_cmd(verify: str) -> list[str]:
    stripped = verify.strip()
    if not stripped:
        return []
    if SHELL_META_RE.search(stripped):
        return ["sh", "-c", stripped]
    return shlex.split(stripped)


def _trim_tail(text: str, max_chars: int = 1200, max_lines: int = 25) -> str:
    lines = text.strip().splitlines()
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        return "..." + joined[-max_chars:]
    return joined


def _run_verify(worktree: Path, verify: str, *, timeout: int = 300) -> tuple[bool, str, str, list[str]]:
    resolved_verify = _detect_default_verify(worktree, verify)
    cmd = _build_verify_cmd(resolved_verify)
    if not cmd:
        return True, "skipped", "", ["verify command empty; skipped"]

    notes: list[str] = []
    if resolved_verify != verify:
        notes.append(f"auto-detected verify command: {resolved_verify}")
    agent_box = shutil.which("agent-box")
    if agent_box:
        box_cmd = [agent_box, "--dir", str(worktree), "--", *cmd]
        try:
            res = subprocess.run(
                box_cmd,
                cwd=worktree,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except OSError as exc:
            notes.append(f"agent-box failed to start ({exc}); fell back to host")
        except subprocess.TimeoutExpired:
            return False, "agent-box", f"verify timed out after {timeout}s", notes
        else:
            combined = f"{res.stdout}\n{res.stderr}".strip()
            infra_reason = _is_agent_box_infra_failure(res.returncode, combined)
            if infra_reason is None:
                ok = res.returncode == 0
                tail = "" if ok else _trim_tail(combined or f"exit {res.returncode}")
                return ok, "agent-box", tail, notes
            notes.append(f"agent-box unavailable ({infra_reason}); fell back to host")
    else:
        notes.append("agent-box not found on PATH; fell back to host")

    try:
        host_res = subprocess.run(
            cmd,
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        return False, "host", str(exc), notes
    except subprocess.TimeoutExpired:
        return False, "host", f"verify timed out after {timeout}s", notes

    combined = f"{host_res.stdout}\n{host_res.stderr}".strip()
    ok = host_res.returncode == 0
    tail = "" if ok else _trim_tail(combined or f"exit {host_res.returncode}")
    return ok, "host", tail, notes


def _trim_diff(raw_diff: str, max_chars: int) -> str:
    if max_chars <= 0 or len(raw_diff) <= max_chars:
        return raw_diff
    omitted = len(raw_diff) - max_chars
    return raw_diff[:max_chars] + f"\n... [truncated {omitted} chars]"


def _check_expected_files(
    changed: Sequence[str],
    resolved_expected: Sequence[str],
    blockers: list[str],
    notes: list[str],
) -> None:
    if not resolved_expected:
        return
    for path in changed:
        if not _matches_expected(path, resolved_expected):
            if _is_test_path(path):
                notes.append(f"test file outside expected files (allowed for TDD): {path}")
            else:
                blockers.append(f"outside expected files: {path}")


def _run_precheck_ws(
    ticket_id: str,
    ws: Path | str,
    project_root: Path,
    *,
    verify: str,
    resolved_expected: Sequence[str],
    allow_test_deletion: bool = False,
    notes: list[str],
    max_diff_chars: int,
    verify_timeout: int,
) -> dict[str, object]:
    ws_mod = _load_workspace()
    blockers: list[str] = []
    verify_ok = False
    verify_runner = "none"
    diff_stat = ""
    diff_payload = ""
    base_ref = ""
    ws_path_str = str(ws)
    ws_path: Path | None = None
    ws_diff: dict[str, object] | None = None

    try:
        ws_path = ws_mod.validate_ws_path(project_root, Path(ws))
        ws_path_str = str(ws_path)
        ws_diff = ws_mod.diff_workspace(project_root, ws_path)
    except (ValueError, RuntimeError, OSError) as exc:
        blockers.append(f"workspace error: {exc}")

    if ws_diff is not None and ws_path is not None:
        base_ref = str(ws_diff.get("base_commit") or "")
        changed_raw = ws_diff.get("changed_files")
        changed = [p for p in changed_raw if isinstance(p, str)] if isinstance(changed_raw, list) else []
        unified_diff = str(ws_diff.get("unified_diff") or "")

        blockers.extend(_workspace_diff_problems(ws_diff))
        _check_expected_files(changed, resolved_expected, blockers, notes)
        _apply_test_regressions(
            _find_test_regressions_ws(project_root, base_ref, ws_path, changed, unified_diff),
            allow_test_deletion=allow_test_deletion,
            blockers=blockers,
            notes=notes,
        )
        diff_stat = _format_ws_diff_stat(ws_diff)

        try:
            verify_ok, verify_runner, verify_tail, verify_notes = _run_verify(
                ws_path, verify, timeout=verify_timeout
            )
            notes.extend(verify_notes)
            if not verify_ok:
                detail = f": {verify_tail}" if verify_tail else ""
                blockers.append(f"verify failed ({verify_runner}){detail}")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            verify_ok = False
            blockers.append(f"verify error: {exc}")

        passed = verify_ok and not blockers
        if passed:
            diff_payload = _trim_diff(unified_diff, max_diff_chars)
    else:
        passed = False

    return {
        "ticket": ticket_id,
        "branch": "",
        "ws": ws_path_str,
        "base": base_ref,
        "passed": passed,
        "verify_ok": verify_ok,
        "verify_runner": verify_runner,
        "blockers": blockers,
        "notes": notes,
        "diff_stat": diff_stat,
        "diff": diff_payload,
    }


def run_precheck(
    ticket: int | str,
    branch: str | None = None,
    *,
    ws: Path | str | None = None,
    project: Path | str = ".",
    verify: str = "make verify",
    base: str | None = None,
    expected_files: Sequence[str] | None = None,
    ticket_body: str | None = None,
    allow_test_deletion: bool | None = None,
    max_diff_chars: int = 12_000,
    verify_timeout: int = 300,
) -> dict[str, object]:
    """Run deterministic pre-review checks for ``branch`` or CoW workspace ``ws``."""
    if (branch is None) == (ws is None):
        raise ValueError("specify exactly one of branch or ws")

    ticket_id = _normalise_ticket(ticket)
    project_root = Path(project).resolve()

    notes: list[str] = []
    resolved_expected: list[str]
    labels: frozenset[str] = frozenset()
    if expected_files is not None:
        resolved_expected = [e.strip().removeprefix("./") for e in expected_files if e.strip()]
    else:
        body = ticket_body
        if body is None:
            body, labels, fetch_note = fetch_ticket_metadata(ticket_id, project_root)
            if fetch_note:
                notes.append(f"expected files skipped ({fetch_note})")
        resolved_expected = parse_expected_files(body or "")

    resolved_allow_test_deletion = (
        ("allow-test-deletion" in labels) if allow_test_deletion is None else bool(allow_test_deletion)
    )

    if ws is not None:
        return _run_precheck_ws(
            ticket_id,
            ws,
            project_root,
            verify=verify,
            resolved_expected=resolved_expected,
            allow_test_deletion=resolved_allow_test_deletion,
            notes=notes,
            max_diff_chars=max_diff_chars,
            verify_timeout=verify_timeout,
        )

    assert branch is not None
    branch_ref = _validate_ref(branch, "branch")
    blockers: list[str] = []
    verify_ok = False
    verify_runner = "none"
    diff_stat = ""
    diff_payload = ""

    base_ref = _resolve_base(project_root, base)

    if (
        _git(
            project_root, "rev-parse", "--verify", "--quiet", f"{branch_ref}^{{commit}}", check=False
        ).returncode
        != 0
    ):
        blockers.append(f"branch not found: {branch_ref}")
    if (
        _git(
            project_root, "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}", check=False
        ).returncode
        != 0
    ):
        blockers.append(f"base ref not found: {base_ref}")

    if not blockers:
        try:
            blockers.extend(guards.diff_problems(project_root, base_ref, branch_ref))
            changed = [
                line
                for line in _git(
                    project_root, "diff", "--name-only", "--no-renames", f"{base_ref}...{branch_ref}"
                ).stdout.splitlines()
                if line.strip()
            ]
            _check_expected_files(changed, resolved_expected, blockers, notes)
            _apply_test_regressions(
                _find_test_regressions(project_root, base_ref, branch_ref, changed),
                allow_test_deletion=resolved_allow_test_deletion,
                blockers=blockers,
                notes=notes,
            )
            diff_stat = _git(project_root, "diff", "--stat", f"{base_ref}...{branch_ref}").stdout.strip()
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            blockers.append(f"git diff failed: {exc}")

    worktree = project_root / ".worktrees" / f"review-t-{ticket_id}"
    created_worktree = False
    if not any(b.startswith(("branch not found:", "base ref not found:")) for b in blockers):
        try:
            worktree.parent.mkdir(parents=True, exist_ok=True)
            _git(project_root, "worktree", "add", "--detach", str(worktree), branch_ref)
            created_worktree = True
            verify_ok, verify_runner, verify_tail, verify_notes = _run_verify(
                worktree, verify, timeout=verify_timeout
            )
            notes.extend(verify_notes)
            if not verify_ok:
                detail = f": {verify_tail}" if verify_tail else ""
                blockers.append(f"verify failed ({verify_runner}){detail}")
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            verify_ok = False
            blockers.append(f"worktree/verify error: {exc}")
        finally:
            if created_worktree or worktree.exists():
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(worktree)],
                    cwd=project_root,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if worktree.exists():
                    shutil.rmtree(worktree, ignore_errors=True)
                    subprocess.run(
                        ["git", "worktree", "prune"],
                        cwd=project_root,
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                with suppress(OSError):
                    worktree.parent.rmdir()

    passed = verify_ok and not blockers
    if passed:
        with suppress(RuntimeError, OSError, subprocess.TimeoutExpired):
            raw_diff = _git(project_root, "diff", f"{base_ref}...{branch_ref}").stdout
            diff_payload = _trim_diff(raw_diff, max_diff_chars)

    return {
        "ticket": ticket_id,
        "branch": branch_ref,
        "base": base_ref,
        "passed": passed,
        "verify_ok": verify_ok,
        "verify_runner": verify_runner,
        "blockers": blockers,
        "notes": notes,
        "diff_stat": diff_stat,
        "diff": diff_payload,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deterministic pre-review gate for ticket branches/workspaces.")
    p.add_argument("--ticket", required=True, help="Ticket number (e.g. 33 or #33)")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--branch", default=None, help="Branch name to validate")
    target.add_argument("--ws", default=None, help="CoW workspace path under <project>/.ws/ to validate")
    p.add_argument("--verify", default="make verify", help="Verification command (default: 'make verify')")
    p.add_argument("--project", default=".", help="Repository root (default: '.')")
    p.add_argument("--base", default=None, help="Base ref (default: origin/<default-branch>)")
    p.add_argument(
        "--expected-file",
        dest="expected_files",
        action="append",
        default=None,
        help="Expected file path/glob (repeatable; skips GitHub lookup)",
    )
    p.add_argument("--ticket-body-file", default=None, help="Path to markdown ticket body")
    p.add_argument("--max-diff-chars", type=int, default=12_000, help="Max diff characters on pass")
    return p


def main(argv: list[str] | None = None, *, ticket_body: str | None = None) -> int:
    args = _build_parser().parse_args(argv)
    body = ticket_body
    if body is None and args.ticket_body_file:
        body = Path(args.ticket_body_file).read_text(encoding="utf-8")
    result = run_precheck(
        args.ticket,
        args.branch,
        ws=args.ws,
        project=args.project,
        verify=args.verify,
        base=args.base,
        expected_files=args.expected_files,
        ticket_body=body,
        max_diff_chars=args.max_diff_chars,
    )
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
